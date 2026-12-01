"""Runtime WebApi attribute and snapshot commands."""

from __future__ import annotations

import hashlib
import json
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
from .. import xml_store as xs

COUNTERS = ("处理帧数", "检测总数", "发送帧数")
NATIVE_FRAME_ID_ATTRS = ("帧序号", "帧编号", "帧ID", "图像帧号", "FrameId", "frame_id")
DEFAULT_SNAP_ATTRS = ["总处理时间", "是否合格", "错误对象列表", "检测数量", "发送帧数", "帧率fps"]
DEFAULT_IMAGE_CANDIDATES = ("输出图像", "结果图像", "处理后图像", "图像", "输入图像")


def _today_log_path(cfg: RuntimeConfig) -> Path:
    return cfg.log_dir / f"{time.strftime('%Y%m%d')}.log"


def _log_size(cfg: RuntimeConfig) -> int:
    try:
        return _today_log_path(cfg).stat().st_size
    except OSError:
        return 0


def _image_log_reasons(cfg: RuntimeConfig, since: int, limit: int = 6) -> list[str]:
    """Read new GBK log entries explaining empty get-component-image responses."""
    try:
        raw = _today_log_path(cfg).read_bytes()
    except OSError:
        return []
    text = raw[max(0, since) :].decode("gbk", errors="replace")
    lines = [line.strip() for line in text.splitlines() if "GetAttrImg" in line]
    return lines[-limit:]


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


def _persist_plan_dir(cfg: RuntimeConfig) -> Path:
    return cfg.state_dir / "persist_plans"


def persist_plan_path(cfg: RuntimeConfig, project: str) -> Path:
    stem = Path(str(project)).stem.strip()
    safe = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in stem).strip("_") or "default"
    return _persist_plan_dir(cfg) / f"{safe}.json"


def queue_persist_writes(cfg: RuntimeConfig, project: str, writes: list[dict[str, Any]]) -> Path:
    path = persist_plan_path(cfg, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, str] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("pairs"), dict):
                existing = {str(k): str(v) for k, v in loaded["pairs"].items()}
        except Exception:
            existing = {}
    for w in writes:
        attr = str(w.get("attribute") or "")
        val = w.get("readback") if w.get("readback") is not None else w.get("requested")
        if attr and val is not None:
            existing[attr] = str(val)
    payload = {
        "project": Path(str(project)).stem,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pairs": existing,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def apply_pending_persist(cfg: RuntimeConfig, project: str) -> dict[str, Any] | None:
    path = persist_plan_path(cfg, project)
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        pairs = loaded.get("pairs") if isinstance(loaded, dict) else None
    except Exception:
        return None
    if not isinstance(pairs, dict) or not pairs:
        path.unlink(missing_ok=True)
        return None

    proj_file = cfg.resolve_project_file(Path(str(project)).stem)
    doc = xs.ProjectDocument.open(proj_file)
    for full_key, val in pairs.items():
        if "." not in full_key:
            continue
        parts = full_key.split(".")
        if len(parts) == 2:
            doc.set_component_prop(parts[0], parts[1], str(val))
        else:
            doc.set_component_prop(parts[0], ".".join(parts[2:]), str(val), slot_name=parts[1])
    outcome = doc.commit(apply=True, backup_root=cfg.backup_dir, strict=True)
    path.unlink(missing_ok=True)
    return {"applied": True, "project": proj_file.stem, "pairs": dict(pairs), "commit": outcome}


def attr_set(
    cfg: RuntimeConfig,
    pairs: list[str],
    *,
    strict: bool = False,
    persist: bool = False,
    project: str | None = None,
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
    res["persisted_to_xml"] = False
    res["persist_queued"] = False
    res["effect_tier"] = "applied_to_host_runtime"
    if persist:
        target_proj = (project or "").strip()
        if not target_proj:
            try:
                cur = hc.get_attributes(base, ["组件管理器.当前工程名称"])
                target_proj = str(cur.get("组件管理器.当前工程名称") or "").strip()
            except Exception:
                target_proj = ""
        if not target_proj:
            raise ValidationError("使用 --persist 时无法识别当前工程名，请显式传入 --project")
        plan_file = queue_persist_writes(cfg, target_proj, res["writes"])
        res["persist_queued"] = True
        res["persist_project"] = Path(target_proj).stem
        res["persist_plan"] = str(plan_file)
        res["effect_tier"] = "applied_to_host_runtime_queued_persist"
    lines = [f"OK {w['attribute']} = {w['readback']}" for w in res["writes"]]
    return CommandResult(data=res, text="\n".join(lines))


def attr_cmd(
    cfg: RuntimeConfig,
    cmd_json: str,
    *,
    url: str | None = None,
) -> CommandResult:
    """Invoke /mvp/execute-cmd-json with automatic double-JSON decoding."""
    raw_txt = str(cmd_json or "").strip()
    if not raw_txt:
        raise UsageError("请提供命令 JSON 字符串")
    try:
        json.loads(raw_txt)
    except ValueError as exc:
        raise UsageError(f"cmdJson 不是合法 JSON: {exc}") from exc
    base = hc.discover_base(cfg.exe_path, url=url)
    out = hc.execute_cmd_json(base, raw_txt)
    return CommandResult(data=out, text=json.dumps(out["result"], ensure_ascii=False))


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

    # Best-effort native frame ID probe (optional: never fails if platform doesn't expose one)
    native_key: str | None = None
    for cand_attr in NATIVE_FRAME_ID_ATTRS:
        if cand_attr in available:
            native_key = f"{comp}.{cand_attr}"
            break
        if cand_attr in sync_avail:
            native_key = f"{sync_name}.{cand_attr}"
            break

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
    read_keys = list(qualified_attrs)
    if native_key and native_key not in read_keys:
        read_keys.append(native_key)
    raw_vals = hc.get_attributes(base, read_keys) if read_keys else {}
    attr_values = {a: raw_vals.get(f"{comp}.{a}") for a in present_attrs}
    native_before = raw_vals.get(native_key) if native_key else None
    unavailable = [a for a in req_attrs if a in missing_attrs or attr_values.get(a) is None]

    # Fetch image
    image_data: dict[str, Any] | None = None
    candidates = ([image_attr] if image_attr in available else []) if image_attr else [c for c in DEFAULT_IMAGE_CANDIDATES if c in available]
    fmts = ["BGR24", "MONO8", "jpg"] if png else ["jpg"]
    log_before = _log_size(cfg) if candidates else 0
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

    image_diagnostics: dict[str, Any] | None = None
    if image_data is None and candidates:
        image_diagnostics = {
            "tried_attrs": candidates,
            "tried_formats": fmts,
            "log_reasons": _image_log_reasons(cfg, log_before),
        }

    post_keys = list(counters_q)
    if native_key and native_key not in post_keys:
        post_keys.append(native_key)
    post_vals = hc.get_attributes(base, post_keys) if post_keys else {}
    counter_after_image = {k: post_vals.get(k) for k in counters_q}
    native_after = post_vals.get(native_key) if native_key else None

    primary_delta: int | None = None
    if counters_q:
        b_val = _counter_int(counter_before.get(counters_q[0]))
        aw_val = _counter_int(counter_after_wait.get(counters_q[0]))
        if b_val is not None and aw_val is not None:
            primary_delta = aw_val - b_val

    stable_during_capture = bool(counters_q) and all(
        counter_after_wait.get(k) == counter_after_image.get(k) for k in counters_q
    )
    frame_verified = bool(fresh) and stable_during_capture
    if wait > 0 and fresh and not frame_verified and sync_failure is None:
        sync_failure = "counter_changed_during_capture"

    native_id_val = (
        str(native_before).strip()
        if native_key and native_before is not None and str(native_before).strip() != "" and str(native_before) == str(native_after)
        else None
    )
    native_matched = native_id_val is not None

    if wait > 0:
        if frame_verified and native_matched:
            tier, confidence = "native_verified", "high"
        elif frame_verified and primary_delta == 1:
            tier, confidence = "capture_window_stable", "high"
        elif frame_verified:
            tier, confidence = "counter_jump", "low"
        elif fresh:
            tier, confidence = "counter_changed_during_capture", "none"
        else:
            tier, confidence = "unverified", "none"
    else:
        if image_data is not None or any(v is not None for v in attr_values.values()):
            tier = "cached_read"
            confidence = "high" if native_matched else "cached"
        else:
            tier, confidence = "unverified", "none"

    frame_id: str | None = None
    frame_kind = "none"
    if native_matched and native_key:
        frame_kind = "native"
        frame_id = f"vcli-native-{native_key}:{native_id_val}"
    elif image_data is not None and (fresh is True or wait == 0):
        basis = {
            "component": comp,
            "sync_component": sync_name,
            "before": counter_before,
            "after_wait": counter_after_wait,
            "after_image": counter_after_image,
            "image_sha256": image_data["sha256"],
            "wait": wait,
        }
        digest = hashlib.sha256(json.dumps(basis, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:24]
        frame_kind = "derived" if fresh is True else "cached"
        frame_id = f"vcli-{frame_kind}-{digest}"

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
            "id": frame_id,
            "kind": frame_kind,
            "tier": tier,
            "confidence": confidence,
            "native": native_matched,
            "native_attr": native_key,
            "native_id": native_id_val,
            "atomic": False,
            "verified": frame_verified,
            "primary_delta": primary_delta,
            "stable_during_capture": stable_during_capture,
            "sync_component": sync_name,
            "before": counter_before,
            "after_wait": counter_after_wait,
            "after_image": counter_after_image,
        },
        "attrs": attr_values,
        "image": image_data,
        "image_diagnostics": image_diagnostics,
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
