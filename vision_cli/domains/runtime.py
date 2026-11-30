"""Runtime WebApi attribute and snapshot commands."""

from __future__ import annotations

import hashlib
import os
import struct
import time
import zlib
from pathlib import Path
from typing import Any

from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError, ValidationError
from .. import host_client as hc

COUNTERS = ("处理帧数", "检测总数", "发送帧数")
DEFAULT_SNAP_ATTRS = ["总处理时间", "是否合格", "错误对象列表", "检测数量", "发送帧数", "帧率fps"]
DEFAULT_IMAGE_CANDIDATES = ("输出图像", "结果图像", "处理后图像", "图像", "输入图像")


def attr_list(cfg: RuntimeConfig, *, url: str | None = None) -> CommandResult:
    base = hc.discover_base(cfg.exe_path, url=url)
    names = hc.get_components(base)
    return CommandResult(
        data={"base": base, "count": len(names), "components": names},
        text="\n".join(names),
    )


def attr_info(cfg: RuntimeConfig, comp: str, *, url: str | None = None) -> CommandResult:
    base = hc.discover_base(cfg.exe_path, url=url)
    info = hc.get_component_info(base, comp)
    lines = [f"组件: {comp}"]
    for row in info["attributes"]:
        lines.append(f"  {row['name']:28s} = {row['value']} [{row['type']}] {row['range']}")
    return CommandResult(
        data={
            "base": base,
            "component": comp,
            "describe": info["describe"],
            "attributes": info["attributes"],
        },
        text="\n".join(lines),
    )


def attr_get(cfg: RuntimeConfig, keys: list[str], *, url: str | None = None) -> CommandResult:
    for k in keys:
        if "." not in k:
            raise UsageError(f"属性名格式应为 组件.属性，收到: {k}")
    base = hc.discover_base(cfg.exe_path, url=url)
    values = hc.get_attributes(base, keys)
    lines = [f"{k} = {values.get(k)}" for k in keys]
    return CommandResult(data={"base": base, "values": values}, text="\n".join(lines))


def attr_set(
    cfg: RuntimeConfig,
    pairs: list[str],
    *,
    strict: bool = False,
    url: str | None = None,
) -> CommandResult:
    parsed: list[tuple[str, str]] = []
    for raw in pairs:
        if "=" not in raw:
            raise UsageError(f"写入格式应为 组件.属性=值，收到: {raw}")
        k, v = raw.split("=", 1)
        if "." not in k or not k.split(".", 1)[0] or not k.split(".", 1)[1]:
            raise UsageError(f"属性名格式应为 组件.属性=值，收到: {raw}")
        parsed.append((k, v))
    base = hc.discover_base(cfg.exe_path, url=url)
    res = hc.set_attributes_verified(base, parsed, strict=strict)
    lines = [f"OK {w['attribute']} = {w['readback']}" for w in res["writes"]]
    return CommandResult(data=res, text="\n".join(lines))


def _encode_png(width: int, height: int, channels: int, raw: bytes) -> bytes:
    need = width * height * channels
    if len(raw) < need:
        raise ValidationError(f"像素字节不足: 预期 {need}, 实际 {len(raw)}")
    if channels == 3:
        buf = bytearray(need)
        for i in range(0, need, 3):
            buf[i], buf[i + 1], buf[i + 2] = raw[i + 2], raw[i + 1], raw[i]
        pixels = bytes(buf)
    else:
        pixels = raw[:need]
    scanlines = b"".join(b"\x00" + pixels[y * width * channels : (y + 1) * width * channels] for y in range(height))
    color_type = 0 if channels == 1 else 2

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(scanlines, 6)) + chunk(b"IEND", b"")


def _counter_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(float(str(val).strip()))
    except (ValueError, TypeError):
        return None


def snap(
    cfg: RuntimeConfig,
    comp: str,
    *,
    attrs: list[str] | None = None,
    image_attr: str | None = None,
    out: str | None = None,
    png: bool = False,
    wait: float = 0.0,
    sync_comp: str | None = None,
    url: str | None = None,
) -> CommandResult:
    if image_attr is not None and not image_attr.strip():
        raise UsageError("--image 不能为空白")
    if out is not None and not out.strip():
        raise UsageError("--out 不能为空白")
    if wait < 0:
        raise UsageError("--wait 不能为负数")

    base = hc.discover_base(cfg.exe_path, url=url)
    info = hc.get_component_info(base, comp)
    available = [row["name"] for row in info["attributes"]]

    explicit_attrs = attrs is not None
    req_attrs = list(attrs) if attrs is not None else [a for a in DEFAULT_SNAP_ATTRS if a in available]
    present_attrs = [a for a in req_attrs if a in available]
    missing_attrs = [a for a in req_attrs if a not in available]

    sync_name = sync_comp or comp
    sync_info = info if sync_name == comp else hc.get_component_info(base, sync_name)
    sync_avail = [row["name"] for row in sync_info["attributes"]]
    counters = [c for c in COUNTERS if c in sync_avail]
    counters_q = [f"{sync_name}.{c}" for c in counters]

    counter_before = hc.get_attributes(base, counters_q) if counters_q else {}
    counter_after_wait = dict(counter_before)
    fresh: bool | None = None
    sync_failure: str | None = None

    if wait > 0:
        if not counters_q:
            fresh = False
            sync_failure = "no_sync_counter"
        else:
            primary = counters_q[0]
            baseline = _counter_int(counter_before.get(primary))
            if baseline is None:
                fresh = False
                sync_failure = "invalid_counter_evidence"
            else:
                fresh = False
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline:
                    now = hc.get_attributes(base, counters_q)
                    cur = _counter_int(now.get(primary))
                    if cur is None:
                        sync_failure = "invalid_counter_evidence"
                        counter_after_wait = now
                        break
                    if cur > baseline:
                        fresh = True
                        counter_after_wait = now
                        break
                    if cur < baseline:
                        sync_failure = "counter_reset"
                        counter_after_wait = now
                        break
                    time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
                if not fresh and sync_failure is None:
                    sync_failure = "no_counter_change"

    qualified_attrs = [f"{comp}.{a}" for a in present_attrs]
    raw_vals = hc.get_attributes(base, qualified_attrs)
    attr_values = {a: raw_vals.get(f"{comp}.{a}") for a in present_attrs}
    unavailable = [a for a in req_attrs if a in missing_attrs or attr_values.get(a) is None]

    # Fetch image
    image_data: dict[str, Any] | None = None
    candidates = ([image_attr] if image_attr in available else []) if image_attr else [c for c in DEFAULT_IMAGE_CANDIDATES if c in available]
    fmts = ["BGR24", "MONO8", "jpg"] if png else ["jpg"]
    for cand in candidates:
        for fmt in fmts:
            payload = hc.get_image(base, f"{comp}.{cand}", out_fmt=fmt)
            if payload is None:
                continue
            out_bytes = payload.raw_bytes
            actual_fmt = fmt
            lossless = fmt in ("BGR24", "MONO8")
            if lossless:
                channels = 3 if fmt == "BGR24" else 1
                out_bytes = _encode_png(payload.width, payload.height, channels, payload.raw_bytes)
                actual_fmt = "png"
            target_path = Path(out).resolve() if out else (cfg.state_dir / "snaps" / f"{comp}_{cand}.{actual_fmt}").resolve()
            if png and actual_fmt == "jpg":
                target_path = target_path.with_suffix(".jpg")
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_bytes(out_bytes)
            image_data = {
                "path": str(target_path),
                "attribute": cand,
                "width": payload.width,
                "height": payload.height,
                "bytes": len(out_bytes),
                "format": actual_fmt,
                "lossless": lossless,
                "sha256": hashlib.sha256(out_bytes).hexdigest(),
            }
            break
        if image_data is not None:
            break

    counter_after_image = hc.get_attributes(base, counters_q) if counters_q else {}
    frame_verified = (
        bool(fresh)
        and bool(counters_q)
        and all(counter_after_wait.get(k) == counter_after_image.get(k) for k in counters_q)
    )
    if wait > 0 and fresh and not frame_verified and sync_failure is None:
        sync_failure = "counter_changed_during_capture"

    failure: dict[str, Any] | None = None
    if wait > 0 and (not fresh or not frame_verified):
        failure = {"phase": "sync", "reason": sync_failure or "sync_failed"}
    elif explicit_attrs and unavailable:
        failure = {"phase": "attributes", "reason": "requested_attributes_unavailable", "attributes": unavailable}
    elif (image_attr is not None or out is not None or png) and image_data is None:
        failure = {"phase": "image", "reason": "requested_image_unavailable"}
    elif not explicit_attrs and image_data is None and not any(v is not None for v in attr_values.values()):
        failure = {"phase": "snapshot", "reason": "no_snapshot_data"}

    result_data = {
        "base": base,
        "component": comp,
        "fresh": fresh,
        "frame_identity": {
            "native": False,
            "atomic": False,
            "verified": frame_verified,
            "sync_component": sync_name,
            "before": counter_before,
            "after_wait": counter_after_wait,
            "after_image": counter_after_image,
        },
        "attrs": attr_values,
        "image": image_data,
        "failure": failure,
    }
    if failure is not None:
        raise ValidationError(
            f"snap 未满足数据要求: {failure['reason']}",
            details=result_data,
            partial=bool(image_data or any(v is not None for v in attr_values.values())),
        )
    lines = [f"snap {comp}: fresh={fresh}, attrs={len(attr_values)}, image={image_data['path'] if image_data else None}"]
    return CommandResult(data=result_data, text="\n".join(lines))
