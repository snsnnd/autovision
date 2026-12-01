"""Strict, exe-scoped WebApi HTTP client shared by host verify, attr, and snap."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import RuntimeFailure, ValidationError

PREFIX = "/mvp/"
DEFAULT_PORT = 8090

ROUTES = {
    "get-components-list": {"uiLevel": 0},
    "get-component-info": {"compName": "", "uiLevel": 0},
    "get-attributes": {"attrNames": []},
    "set-attributes": {"attrNames": [], "attrVals": []},
    "get-component-image": {"attrNames": [], "outImgType": ["jpg"]},
    "execute-cmd-json": {"cmdJson": '{"cmd":"test","params":{}}'},
}


def base_of(port: int) -> str:
    return f"http://127.0.0.1:{port}{PREFIX}"


def normalize_url(url: str) -> str:
    return url if url.endswith("/") else url + "/"


def listening_ports_for_exe(exe_path: Path) -> list[int]:
    """Return TCP listening ports belonging ONLY to the configured MVPlatform.exe path."""
    import psutil

    target = os.path.normcase(str(exe_path.resolve()))
    ports: list[int] = []
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            actual_exe = proc.info.get("exe")
            if not actual_exe:
                continue
            if os.path.normcase(str(Path(actual_exe).resolve())) != target:
                continue
            for conn in proc.net_connections(kind="inet"):
                if conn.status == psutil.CONN_LISTEN and conn.laddr:
                    if conn.laddr.port not in ports:
                        ports.append(conn.laddr.port)
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            continue
    return sorted(ports)


def post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout: float = 3.0,
    expect_json: bool = True,
) -> tuple[int, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json, */*")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeFailure(f"HTTP {exc.code} {url}: {detail[:400] or '(空响应体)'}") from exc
    except (urllib.error.URLError, socket.timeout, OSError) as exc:
        raise RuntimeFailure(f"无法连接 WebApi ({url}): {exc}") from exc

    if not raw:
        if expect_json:
            raise RuntimeFailure(f"WebApi 返回空响应体（预期 JSON）: {url}")
        return status, ""

    text = raw.decode("utf-8", errors="replace")
    if not expect_json:
        return status, text.strip()
    try:
        return status, json.loads(text)
    except ValueError as exc:
        raise RuntimeFailure(f"WebApi 返回非 JSON 内容: {text[:200]!r}") from exc


def discover_base(
    exe_path: Path,
    *,
    url: str | None = None,
    port: int | None = None,
    timeout: float = 1.2,
) -> str:
    if url:
        return normalize_url(url)
    candidates = [port] if port is not None else listening_ports_for_exe(exe_path)
    if not candidates:
        raise RuntimeFailure(f"未发现 {exe_path} 的 WebApi 监听端口（请确认工程已加载并启动 WebApi服务）")
    for p in candidates:
        base = base_of(p)
        try:
            _st, data = post_json(base + "get-components-list", ROUTES["get-components-list"], timeout=timeout)
        except RuntimeFailure:
            continue
        if isinstance(data, dict) and isinstance(data.get("compNames"), list):
            return base
    raise RuntimeFailure(f"端口 {candidates} 均未响应 /mvp/get-components-list")


def get_components(base: str) -> list[str]:
    _st, data = post_json(base + "get-components-list", ROUTES["get-components-list"])
    if not isinstance(data, dict) or not isinstance(data.get("compNames"), list):
        raise RuntimeFailure("get-components-list 响应缺少 compNames 数组")
    names = data["compNames"]
    if any(not isinstance(item, str) or not item for item in names):
        raise RuntimeFailure("get-components-list 返回非法组件名")
    return list(names)


def get_component_info(base: str, comp: str) -> dict[str, Any]:
    """Return strict normalized schema for one runtime component."""
    _st, data = post_json(
        base + "get-component-info",
        dict(ROUTES["get-component-info"], compName=comp),
    )
    if not isinstance(data, dict):
        raise RuntimeFailure("get-component-info 响应必须是 JSON 对象")
    names = data.get("attrNames")
    if not isinstance(names, list) or any(not isinstance(n, str) or not n for n in names):
        raise RuntimeFailure("get-component-info attrNames 必须是非空字符串数组")
    if len(names) != len(set(names)):
        raise RuntimeFailure("get-component-info attrNames 含重复属性名")

    cols: dict[str, list[Any]] = {}
    for key in ("attrVals", "attrTypes", "attrRanges"):
        arr = data.get(key)
        if not isinstance(arr, list) or len(arr) != len(names):
            raise RuntimeFailure(f"get-component-info {key} 缺失或与 attrNames 长度不一致")
        cols[key] = arr

    attributes = [
        {
            "name": name,
            "value": cols["attrVals"][idx],
            "type": cols["attrTypes"][idx],
            "range": cols["attrRanges"][idx],
        }
        for idx, name in enumerate(names)
    ]
    return {
        "component": comp,
        "describe": data.get("compDescribe", ""),
        "attributes": attributes,
        "by_name": {row["name"]: row for row in attributes},
    }


def get_attributes(base: str, attr_names: list[str]) -> dict[str, Any]:
    if not attr_names:
        return {}
    _st, data = post_json(
        base + "get-attributes",
        dict(ROUTES["get-attributes"], attrNames=attr_names),
    )
    if not isinstance(data, dict) or not isinstance(data.get("attrVals"), list):
        raise RuntimeFailure("get-attributes 响应必须包含 attrVals 数组")
    vals = data["attrVals"]
    if "attrNames" in data:
        names = data["attrNames"]
        if not isinstance(names, list) or len(names) != len(vals):
            raise RuntimeFailure("get-attributes attrNames 与 attrVals 长度不匹配")
        seen: set[str] = set()
        for name in names:
            if not isinstance(name, str) or name not in attr_names or name in seen:
                raise RuntimeFailure(f"get-attributes 返回未请求或重复的属性: {name!r}")
            seen.add(name)
        mapped = dict(zip(names, vals))
        return {name: mapped.get(name) for name in attr_names}
    if len(vals) > len(attr_names):
        raise RuntimeFailure("get-attributes 返回值数量超出请求数量")
    return {name: (vals[idx] if idx < len(vals) else None) for idx, name in enumerate(attr_names)}


def _finite_number(value: str) -> bool:
    try:
        num = float(value)
        return num == num and abs(num) != float("inf")
    except (TypeError, ValueError):
        return False


def strict_value_error(value: str, meta: dict[str, Any]) -> str | None:
    type_id = meta.get("type")
    raw_range = str(meta.get("range") or "")
    text = str(value).strip()
    if type_id in (5, 10):
        if text.lower() not in ("true", "false", "1", "0"):
            return "布尔属性应为 true/false/1/0"
    elif type_id == 1:
        if not re.fullmatch(r"[+-]?\d+", text):
            return "整数属性应为十进制整数"
    elif type_id == 3:
        if not _finite_number(text):
            return "数值属性应为有限数字"
    elif type_id in (100, 101):
        num = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
        pat = rf"\(\s*{num}\s*,\s*{num}\s*\)(?:,\(\s*{num}\s*,\s*{num}\s*\)|,\s*{num})?"
        if not re.fullmatch(pat, text):
            return "坐标属性格式无法解析"
        coords = re.findall(num, text)
        if any(not _finite_number(c) for c in coords):
            return "坐标属性必须为有限数字"

    if raw_range and ";" in raw_range and type_id in (4, 9):
        choices = [x for x in raw_range.split(";") if x != ""]
        if choices and text not in choices:
            return f"值不在枚举范围内: {raw_range}"
    return None


def values_equal(expected: Any, actual: Any) -> bool:
    if expected == actual:
        return True
    if expected is None or actual is None:
        return False
    norm = {"true": "1", "false": "0"}
    left = norm.get(str(expected).strip().lower(), str(expected).strip())
    right = norm.get(str(actual).strip().lower(), str(actual).strip())
    if left == right:
        return True
    try:
        return abs(float(left) - float(right)) < 1e-9
    except ValueError:
        return False


def set_attributes_verified(
    base: str,
    pairs: list[tuple[str, str]],
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Validate (if strict), POST set-attributes, and verify via independent readback."""
    if not pairs:
        raise ValidationError("未提供任何属性写入项")

    if strict:
        by_comp: dict[str, list[tuple[str, str]]] = {}
        for full_name, val in pairs:
            if "." not in full_name:
                raise ValidationError(f"属性名必须为 组件.属性 格式: {full_name}")
            comp, attr = full_name.split(".", 1)
            by_comp.setdefault(comp, []).append((attr, val))
        errors_found: list[str] = []
        for comp, items in by_comp.items():
            schema = get_component_info(base, comp)["by_name"]
            for attr, val in items:
                meta = schema.get(attr)
                if meta is None:
                    errors_found.append(f"{comp}.{attr}: 属性不存在")
                else:
                    reason = strict_value_error(val, meta)
                    if reason:
                        errors_found.append(f"{comp}.{attr}: {reason}")
        if errors_found:
            raise ValidationError("严格属性预检失败: " + "; ".join(errors_found))

    names = [k for k, _ in pairs]
    vals = [v for _, v in pairs]
    status, text = post_json(
        base + "set-attributes",
        dict(ROUTES["set-attributes"], attrNames=names, attrVals=vals),
        timeout=5.0,
        expect_json=False,
    )
    if text.strip().upper() != "OK":
        raise ValidationError(
            f"set-attributes 未确认成功 (HTTP {status}): {text[:300]!r}",
            details={"server": {"status": status, "text": text}},
        )

    readback = get_attributes(base, names)
    writes: list[dict[str, Any]] = []
    diffs: list[str] = []
    for name, req_val in pairs:
        got = readback.get(name)
        same = got is not None and values_equal(req_val, got)
        writes.append({"attribute": name, "requested": req_val, "readback": got, "consistent": same})
        if not same:
            diffs.append(f"{name}: requested={req_val!r}, readback={got!r}")

    if diffs:
        raise ValidationError(
            "set-attributes 返回 OK，但读回校验不一致: " + "; ".join(diffs),
            details={"server": {"status": status, "text": text}, "writes": writes},
            partial=True,
        )
    return {"base": base, "server": {"status": status, "text": text}, "writes": writes}


@dataclass(frozen=True)
class ImagePayload:
    attribute: str
    width: int
    height: int
    img_type: str
    raw_bytes: bytes


def get_image(base: str, qualified_attr: str, out_fmt: str = "jpg") -> ImagePayload | None:
    """Fetch one image attribute with strict parallel-array & Base64 validation."""
    _st, data = post_json(
        base + "get-component-image",
        {"attrNames": [qualified_attr], "outImgType": [out_fmt]},
        timeout=6.0,
    )
    if not isinstance(data, dict):
        raise RuntimeFailure("get-component-image 响应必须是 JSON 对象")
    required_keys = ("attrNames", "imgWidth", "imgHeight", "imgType", "imgData")
    for key in required_keys:
        if not isinstance(data.get(key), list):
            raise RuntimeFailure(f"get-component-image 响应缺少数组字段 {key}")

    names = data["attrNames"]
    if not names:
        return None
    lengths = {len(data[key]) for key in required_keys}
    if len(lengths) != 1:
        raise RuntimeFailure("get-component-image 响应数组长度不一致")
    if qualified_attr not in names:
        raise RuntimeFailure(f"get-component-image 未返回请求属性 {qualified_attr}")

    idx = names.index(qualified_attr)
    try:
        width = int(data["imgWidth"][idx])
        height = int(data["imgHeight"][idx])
    except (TypeError, ValueError) as exc:
        raise RuntimeFailure(f"get-component-image 返回非法图像尺寸: {exc}") from exc
    if width <= 0 or height <= 0:
        raise RuntimeFailure(f"get-component-image 返回非正图像尺寸: {width}x{height}")

    encoded = data["imgData"][idx]
    if not isinstance(encoded, str) or not encoded.strip():
        raise RuntimeFailure("get-component-image 返回空图像载荷")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RuntimeFailure(f"get-component-image 返回非法 Base64: {exc}") from exc
    if not raw:
        raise RuntimeFailure("get-component-image 解码后图像为空")

    return ImagePayload(
        attribute=qualified_attr,
        width=width,
        height=height,
        img_type=str(data["imgType"][idx] or out_fmt),
        raw_bytes=raw,
    )


def execute_cmd_json(base: str, cmd_json: str | dict[str, Any]) -> dict[str, Any]:
    """Call /mvp/execute-cmd-json and unwrap double-JSON-encoded payloads automatically."""
    raw_cmd = cmd_json if isinstance(cmd_json, str) else json.dumps(cmd_json, ensure_ascii=False)
    status, data = post_json(
        base + "execute-cmd-json",
        {"cmdJson": raw_cmd},
        timeout=6.0,
        expect_json=False,
    )
    decoded: Any = data
    for _ in range(3):
        if isinstance(decoded, str):
            stripped = decoded.strip()
            if stripped.startswith(("{", "[", '"')):
                try:
                    decoded = json.loads(stripped)
                    continue
                except ValueError:
                    pass
        break
    return {
        "base": base,
        "status": status,
        "cmd": raw_cmd,
        "raw": data,
        "result": decoded,
    }
