"""Runtime WebApi attribute and snapshot commands."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import statistics
import struct
import time
import zlib
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from ..config import RuntimeConfig
from ..envelope import CommandResult, read_stdin_text
from ..errors import CliError, RuntimeFailure, UsageError, ValidationError
from .. import host_client as hc
from .. import native_client as nc
from .. import xml_store as xs

COUNTERS = ("处理帧数", "检测总数", "发送帧数")
IMAGE_SOURCE_COMPONENT_HINTS = ("图像源", "虚拟相机", "相机", "采集", "图像采集")
IMAGE_SOURCE_COUNTER_ATTRS = (
    "发送帧数", "采集帧数", "输入帧数", "处理帧数", "当前帧", "帧数", "帧序号", "帧编号", "帧ID", "图像帧号", "FrameId", "frame_id",
)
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


def _attr_baseline_defaults(cfg: RuntimeConfig, comp: str, project: str | None) -> tuple[dict[str, str], str]:
    """Resolve baseline default property values for changed-only filtering."""
    from .. import catalog

    if project:
        try:
            proj_path = cfg.resolve_project_file(project)
            if proj_path.is_file():
                blk = xs.top_component_map(xs.read_text(proj_path)).get(comp)
                if blk is not None:
                    return dict(xs.props_of(xs.own_text(blk))), "project_xml"
        except Exception:
            pass

    base_type = xs.INST_RE.match(comp).group(1) if xs.INST_RE.match(comp) else comp
    try:
        info = catalog.show_type(cfg, base_type)
        tpls = info.get("templates") or []
        if tpls and isinstance(tpls[0].get("props"), dict):
            return {str(k): str(v) for k, v in tpls[0]["props"].items()}, "template"
        if isinstance(info.get("attributes"), dict) and info["attributes"]:
            return {str(k): str(v) for k, v in info["attributes"].items()}, "catalog"
    except Exception:
        pass
    return {}, "non_empty_heuristic"


def attr_info(
    cfg: RuntimeConfig,
    comp: str,
    *,
    compact: bool = False,
    outputs_only: bool = False,
    changed_only: bool = False,
    project: str | None = None,
    url: str | None = None,
) -> CommandResult:
    base = hc.discover_base(cfg.exe_path, url=url)
    info = hc.get_component_info(base, comp, allow_duplicates=compact)
    attrs = info["attributes"]
    if outputs_only:
        filtered = [row for row in attrs if row.get("output")]
        if not filtered:
            raise ValidationError(
                f"组件 {comp} 未暴露 output 标记属性（HTTP 路由可能不提供该元数据）",
                details={"component": comp, "base": base},
            )
        attrs = filtered
    baseline_source: str | None = None
    if changed_only:
        defaults, baseline_source = _attr_baseline_defaults(cfg, comp, project)
        kept = []
        for row in attrs:
            rname = str(row.get("name") or "")
            rval = str(row.get("value") if row.get("value") is not None else "")
            if row.get("output") or row.get("has_link"):
                kept.append(row)
                continue
            if rname in defaults:
                if not hc.values_equal(rval, defaults[rname]):
                    kept.append(row)
            elif baseline_source == "non_empty_heuristic" and rval not in ("", "0", "false", "False", "none"):
                kept.append(row)
        attrs = kept
    if compact:
        compact_attrs = [
            {k: row[k] for k in ("name", "value", "type", "range") if row.get(k) not in ("", None)}
            for row in attrs
        ]
        lines = [f"{row['name']}={row.get('value')}" for row in compact_attrs]
        data_c: dict[str, Any] = {
            "base": base,
            "component": comp,
            "count": len(compact_attrs),
            "attributes": compact_attrs,
        }
        if changed_only:
            data_c["changed_only"] = True
            data_c["baseline_source"] = baseline_source
        return CommandResult(data=data_c, text="\n".join(lines))
    lines = [f"组件: {comp}"]
    for row in attrs:
        lines.append(f"  {row['name']:28s} = {row['value']} [{row['type']}] {row['range']}")
    data_full: dict[str, Any] = {
        "base": base,
        "component": comp,
        "describe": info["describe"],
        "attributes": attrs,
    }
    if changed_only:
        data_full["changed_only"] = True
        data_full["baseline_source"] = baseline_source
    return CommandResult(data=data_full, text="\n".join(lines))


def attr_get(
    cfg: RuntimeConfig,
    keys: list[str],
    *,
    partial: bool = False,
    compact: bool = False,
    url: str | None = None,
) -> CommandResult:
    for k in keys:
        if "." not in k:
            raise UsageError(f"属性名格式应为 组件.属性，收到: {k}")
    base = hc.discover_base(cfg.exe_path, url=url)
    if partial:
        res = hc.get_attributes_partial(base, keys)
        values = res["values"]
        missing = res["missing"]
        errors = res["errors"]
        if len(missing) == len(keys):
            raise ValidationError(
                f"所有请求属性读取均失败: {', '.join(missing)}",
                details={"base": base, "missing": missing, "errors": errors},
            )
        data: dict[str, Any] = {"base": base, "values": values}
        if missing:
            data["missing"] = missing
            if not compact:
                data["errors"] = errors
        lines = [
            f"{k} = {values.get(k)}" if k not in missing else f"{k} = <MISSING>"
            for k in keys
        ]
        return CommandResult(data=data, text="\n".join(lines), partial=bool(missing))

    values = hc.get_attributes(base, keys)
    lines = [f"{k} = {values.get(k)}" for k in keys]
    return CommandResult(data={"base": base, "values": values}, text="\n".join(lines))


def discover_image_source_counter(base: str) -> dict[str, Any]:
    """Find a counter belonging to an image-source/camera stream.

    Result-aggregation counters are deliberately excluded from automatic
    discovery because they can lag or represent a different stream than the
    requested metrics. Callers may still select any fully-qualified counter
    explicitly.
    """
    discovery: dict[str, Any] = {
        "mode": "image_source_auto",
        "key": None,
        "component": None,
        "attribute": None,
        "candidates": [],
    }
    try:
        components = hc.get_components(base)
    except Exception as exc:
        discovery["error"] = str(exc)
        return discovery

    def score(name: str) -> tuple[int, str]:
        if name.startswith("检测结果综合") or "检测结果综合" in name:
            return (-1, name)
        lowered = name.casefold()
        rank = next((index for index, hint in enumerate(IMAGE_SOURCE_COMPONENT_HINTS) if hint.casefold() in lowered), None)
        return (len(IMAGE_SOURCE_COMPONENT_HINTS) - rank if rank is not None else 0, name)

    candidates = sorted(
        (str(name) for name in components if str(name).strip()),
        key=lambda name: (-score(name)[0], name),
    )
    source_counters: list[str] = []
    for component in candidates:
        if score(component)[0] <= 0:
            continue
        try:
            info = hc.get_component_info(base, component, allow_duplicates=True)
        except Exception:
            continue
        available = {str(row.get("name") or "") for row in info.get("attributes") or []}
        attribute = next((name for name in IMAGE_SOURCE_COUNTER_ATTRS if name in available), None)
        if attribute:
            source_counters.append(f"{component}.{attribute}")

    discovery["candidates"] = source_counters
    if len(source_counters) == 1:
        component, attribute = source_counters[0].rsplit(".", 1)
        discovery.update({
            "key": source_counters[0],
            "component": component,
            "attribute": attribute,
            "selected": True,
        })
    elif len(source_counters) > 1:
        discovery.update({
            "reason": "ambiguous_multiple_image_sources",
            "selected": False,
        })
    else:
        discovery["selected"] = False
    return discovery


def _parse_counter(value: Any) -> int | None:
    """Normalize integral counter spellings without rounding large frame IDs."""
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        return None
    return int(number) if number.is_finite() and number == number.to_integral_value() else None


class _CounterTracker:
    """Deduplicate adjacent observations, not counter values for all time.

    A decrease starts a new counter cycle, including a transition to zero.
    Without a known modulus, reset and wrap cannot be distinguished: both use
    the existing counter_reset flag and retain the signed counter_delta. No
    missing-frame estimate is made across that boundary. Initial zero remains
    an idle observation for compatibility. Opaque tags remain supported, but
    cannot provide numeric delta/reset evidence.

    Counter changes are polling evidence only, never proof of atomic capture.
    """

    def __init__(self) -> None:
        self._last: int | str | None = None

    def observe(self, value: Any) -> dict[str, Any] | None:
        tag = "" if value is None else str(value).strip()
        if not tag:
            return None
        numeric = _parse_counter(tag)
        normalized = numeric if numeric is not None else tag
        if normalized == self._last or (self._last is None and numeric == 0):
            return None
        delta = numeric - self._last if numeric is not None and isinstance(self._last, int) else None
        self._last = normalized
        return {
            "counter": tag,
            "counter_delta": delta,
            "counter_gap": max(0, delta - 1) if delta is not None else 0,
            "counter_reset": delta is not None and delta < 0,
        }


def _wait_for_resume(
    stop_event: Any | None,
    pause_event: Any | None,
    *,
    poll: float = 0.05,
) -> float:
    """Block while ``pause_event`` is clear and return the paused duration.

    ``pause_event`` follows :class:`vision_cli.progress_channel.RequestControl`
    semantics: set means running, clear means paused.  A small bounded wait is
    used so a paused sample never busy-spins and cancellation (which also sets
    the resume event) is observed promptly.  Returns ``0.0`` when there is no
    pause event or it is already set.
    """
    if pause_event is None or not hasattr(pause_event, "is_set"):
        return 0.0
    started = time.monotonic()
    waiter = getattr(pause_event, "wait", None)
    while not pause_event.is_set():
        if stop_event is not None and stop_event.is_set():
            break
        if callable(waiter):
            waiter(poll)
        else:
            time.sleep(poll)
    return max(0.0, time.monotonic() - started)


def _percentile95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * 0.95) - 1))
    return round(ordered[index], 4)


def _summarize_sampled_frames(keys: list[str], frames: list[dict[str, Any]]) -> dict[str, Any]:
    numeric_summary: dict[str, dict[str, Any]] = {}
    categorical_summary: dict[str, dict[str, int]] = {}
    for k in keys:
        nums: list[float] = []
        cats: dict[str, int] = {}
        all_numeric = True
        for fr in frames:
            raw = fr.get("values", {}).get(k)
            if raw is None or str(raw).strip() == "":
                continue
            s = str(raw).strip()
            cats[s] = cats.get(s, 0) + 1
            try:
                val = float(s.removesuffix(";"))
                if math.isfinite(val):
                    nums.append(val)
                else:
                    all_numeric = False
            except (TypeError, ValueError):
                all_numeric = False
        if nums and all_numeric:
            numeric_summary[k] = {
                "count": len(nums),
                "min": round(min(nums), 4),
                "max": round(max(nums), 4),
                "mean": round(statistics.mean(nums), 4),
                "sd": round(statistics.pstdev(nums), 4) if len(nums) > 1 else 0.0,
                "p95": _percentile95(nums),
            }
        elif cats:
            categorical_summary[k] = cats
    return {"numeric": numeric_summary, "categorical": categorical_summary}


def collect_frame_samples(
    base: str,
    keys: list[str],
    *,
    frames: int = 10,
    sync_comp: str | None = None,
    sync_attr: str | None = None,
    sync_counter: str | None = None,
    interval: float = 0.25,
    timeout: float = 25.0,
    partial: bool = True,
    warmup_frames: int = 0,
    stop_event: Any | None = None,
    pause_event: Any | None = None,
    on_sample: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Poll arbitrary runtime attributes across distinct observations.

    ``stop_event`` aborts at the next poll boundary and returns the samples
    collected so far with ``cancelled=True``.  ``pause_event`` (set = running,
    clear = paused) blocks between frames without sampling; paused time does
    not consume the timeout budget.  Both default to ``None`` and leave the
    historical polling behaviour unchanged.

    When a synchronization counter is supplied or an image-source counter is
    discovered automatically, retained rows represent counter transitions
    (including reset/wrap), not atomic frames. If no source counter can be
    discovered, rows represent polling observations and are explicitly marked
    as unsynchronized.
    """
    if frames < 1:
        raise UsageError("--frames 必须大于等于 1")
    if timeout <= 0:
        raise UsageError("--timeout 必须大于 0")
    if interval <= 0:
        raise UsageError("--interval 必须大于 0")
    if warmup_frames < 0:
        raise UsageError("--warmup-frames 不能小于 0")
    for k in keys:
        if "." not in k:
            raise UsageError(f"属性名格式应为 组件.属性，收到: {k}")
    explicit_sync = bool(sync_counter or sync_comp or sync_attr)
    sync_discovery: dict[str, Any] = {"mode": "explicit" if explicit_sync else "polling", "key": None}
    sync_key: str | None = sync_counter
    if sync_attr:
        sync_key = sync_attr if "." in sync_attr else (f"{sync_comp}.{sync_attr}" if sync_comp else None)
        if not sync_key:
            raise UsageError("指定 --sync-attr 无 组件.属性 前缀时必须同时指定 --sync-comp")
    elif sync_comp:
        s_info = hc.get_component_info(base, sync_comp, allow_duplicates=True)
        avail = [r["name"] for r in s_info["attributes"]]
        found = next((c for c in COUNTERS if c in avail), None)
        if found is None:
            raise UsageError(f"同步组件 {sync_comp} 不存在标准计数属性 {COUNTERS}")
        sync_key = f"{sync_comp}.{found}"
    elif not sync_counter:
        sync_discovery = discover_image_source_counter(base)
        sync_key = sync_discovery.get("key")
        if sync_key:
            sync_discovery["selected"] = True
        else:
            sync_discovery["selected"] = False

    if sync_counter and (sync_comp or sync_attr):
        raise UsageError("--sync-counter 不能与 --sync-comp/--sync-attr 同时使用")

    if explicit_sync:
        sync_discovery = {"mode": "explicit", "key": sync_key, "selected": bool(sync_key)}

    poll_keys = list(keys)
    if sync_key and sync_key not in poll_keys:
        poll_keys.append(sync_key)

    captured: list[dict[str, Any]] = []
    discarded: list[dict[str, Any]] = []
    missing_keys: list[str] = []
    counter_tracker = _CounterTracker()
    deadline = time.monotonic() + timeout
    polls = 0
    counter_gap_count = 0
    counter_gap_total = 0
    max_counter_gap = 0
    counter_reset_count = 0
    warnings: list[str] = []
    sync_fallback = False
    cancelled = False

    while len(captured) < frames and time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            cancelled = True
            break
        # Pause between frames: no polling or sample counting while paused.
        # Paused time is excluded from the timeout budget.
        paused = _wait_for_resume(stop_event, pause_event)
        if paused:
            deadline += paused
        if stop_event is not None and stop_event.is_set():
            cancelled = True
            break
        polls += 1
        if partial:
            res = hc.get_attributes_partial(base, poll_keys)
            vals = res["values"]
            missing_keys = res["missing"]
            active_keys = [k for k in poll_keys if k not in missing_keys]
            if not active_keys:
                raise ValidationError(
                    f"采样属性全部不可读取: {', '.join(missing_keys)}",
                    details={"base": base, "missing": missing_keys, "errors": res["errors"]},
                )
            poll_keys = active_keys
        else:
            vals = hc.get_attributes(base, poll_keys)

        row: dict[str, Any] | None = None
        if sync_key and sync_key in vals:
            observation = counter_tracker.observe(vals.get(sync_key))
            if observation is not None:
                if observation["counter_reset"]:
                    counter_reset_count += 1
                counter_gap = observation["counter_gap"]
                if counter_gap:
                    counter_gap_count += 1
                    counter_gap_total += counter_gap
                    max_counter_gap = max(max_counter_gap, counter_gap)
                row = {
                    "index": len(captured) + len(discarded) + 1,
                    **observation,
                    "observed_at": datetime.now().isoformat(timespec="milliseconds"),
                    "values": {k: vals.get(k) for k in keys},
                }
        elif sync_key:
            warning = f"同步属性不可用: {sync_key}"
            if warning not in warnings:
                warnings.append(warning)
            sync_fallback = True
            row = {
                "index": len(captured) + len(discarded) + 1,
                "counter": "",
                "counter_delta": None,
                "counter_gap": 0,
                "counter_reset": False,
                "observed_at": datetime.now().isoformat(timespec="milliseconds"),
                "values": {k: vals.get(k) for k in keys},
            }
        else:
            row = {
                "index": len(captured) + len(discarded) + 1,
                "counter": str(polls),
                "counter_delta": None,
                "counter_gap": 0,
                "counter_reset": False,
                "observed_at": datetime.now().isoformat(timespec="milliseconds"),
                "values": {k: vals.get(k) for k in keys},
            }

        if row is not None:
            if len(discarded) < warmup_frames:
                discarded.append(row)
            else:
                row["index"] = len(captured) + 1
                captured.append(row)
                if on_sample is not None:
                    on_sample(row)

        if len(captured) >= frames:
            break
        if stop_event is not None and stop_event.is_set():
            cancelled = True
            break
        paused = _wait_for_resume(stop_event, pause_event)
        if paused:
            deadline += paused
        if stop_event is not None and stop_event.is_set():
            cancelled = True
            break
        wait_for = min(max(0.05, interval), max(0.0, deadline - time.monotonic()))
        if stop_event is not None:
            if stop_event.wait(wait_for):
                cancelled = True
                break
        else:
            time.sleep(wait_for)

    if cancelled:
        warnings.append("采样已取消，仅返回已采集的部分样本")
    if not sync_key or sync_fallback:
        if sync_discovery.get("mode") == "image_source_auto" and not sync_key:
            warnings.append("未发现图像源计数器，结果按轮询样本记录，不能保证一帧一条")
        else:
            warnings.append("未获得可用同步计数器，结果按轮询样本记录，不能保证一帧一条")
    synchronization = {
        "mode": "counter" if sync_key and not sync_fallback else "polling",
        "selection": sync_discovery.get("mode", "polling"),
        "sync_key": sync_key,
        "auto_source_counter": sync_discovery.get("mode") == "image_source_auto" and bool(sync_key),
        "sync_discovery": sync_discovery,
        "deduplicated": bool(sync_key and not sync_fallback),
        # Counter transitions and polling observations are never proof that
        # attributes, counters and images came from one atomic kernel result.
        "atomic": False,
        "sync_status": "counter_transition" if sync_key and not sync_fallback else "polling",
        "counter_gap_count": counter_gap_count,
        "counter_gap_total": counter_gap_total,
        "max_counter_gap": max_counter_gap,
        "counter_reset_count": counter_reset_count,
        # Without a documented modulus, a decrease may be a reset or a wrap.
        # Record that the boundary is unclassified instead of guessing which.
        "counter_regression_unclassified": counter_reset_count > 0,
        "warnings": list(dict.fromkeys(warnings)),
    }
    result = {
        "schema_version": 2,
        "base": base,
        "keys": list(keys),
        "sync_key": sync_key,
        "requested_frames": frames,
        "warmup_frames": warmup_frames,
        "frames_collected": len(captured),
        "raw_frames_collected": len(captured) + len(discarded),
        "polls": polls,
        "missing": missing_keys,
        "warnings": synchronization["warnings"],
        "synchronization": synchronization,
        "summary": _summarize_sampled_frames(keys, captured),
        "discarded_frames": discarded,
        "frames": captured,
    }
    if cancelled:
        # Additive marker: absent in the historical non-cancelled shape.
        result["cancelled"] = True
    return result


def collect_shm_samples(
    shm_name: str,
    keys: list[str] | None = None,
    *,
    frames: int = 10,
    interval: float = 0.005,
    timeout: float = 25.0,
    warmup_frames: int = 0,
    stop_event: Any | None = None,
    pause_event: Any | None = None,
    on_sample: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Zero-tear lock-free sampling directly from a Win32 SPSC SHM Ring (atomic=True, sync_status=exact).

    ``stop_event`` / ``pause_event`` behave exactly as in
    :func:`collect_frame_samples`: stop returns the partial result with
    ``cancelled=True`` and pause blocks between ring drains.
    """
    from ..shm_bundle import ShmRingReader, normalize_shm_name

    if frames < 1:
        raise UsageError("--frames 必须大于等于 1")
    if timeout <= 0:
        raise UsageError("--timeout 必须大于 0")
    if interval <= 0:
        raise UsageError("--interval 必须大于 0")
    if warmup_frames < 0:
        raise UsageError("--warmup-frames 不能小于 0")

    norm_shm = normalize_shm_name(shm_name)
    req_keys = [str(k).strip() for k in (keys or []) if str(k).strip()]
    eff_keys: list[str] = list(req_keys)

    captured: list[dict[str, Any]] = []
    discarded: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    deadline = time.monotonic() + timeout
    polls = 0
    last_id: int | None = None
    counter_gap_count = 0
    counter_gap_total = 0
    max_counter_gap = 0
    counter_reset_count = 0
    warnings: list[str] = []
    cancelled = False

    with ShmRingReader(norm_shm) as reader:
        while len(captured) < frames and time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                cancelled = True
                break
            paused = _wait_for_resume(stop_event, pause_event)
            if paused:
                deadline += paused
            if stop_event is not None and stop_event.is_set():
                cancelled = True
                break
            polls += 1
            try:
                batch = reader.drain_new()
            except FileNotFoundError:
                batch = []

            for fr in batch:
                if not req_keys:
                    for mk in fr.metrics.keys():
                        if mk not in eff_keys:
                            eff_keys.append(mk)
                row_vals: dict[str, Any] = {}
                for k in eff_keys:
                    if k in fr.metrics:
                        row_vals[k] = fr.metrics[k]
                        seen_keys.add(k)
                    elif "." in k:
                        short = k.split(".", 1)[1]
                        if short in fr.metrics:
                            row_vals[k] = fr.metrics[short]
                            seen_keys.add(k)
                        else:
                            row_vals[k] = None
                    else:
                        row_vals[k] = None

                id_delta = (fr.inspection_id - last_id) if last_id is not None else None
                counter_reset = id_delta is not None and id_delta <= 0
                counter_gap = max(0, id_delta - 1) if (id_delta is not None and id_delta > 0) else 0
                if counter_reset:
                    counter_reset_count += 1
                if counter_gap:
                    counter_gap_count += 1
                    counter_gap_total += counter_gap
                    max_counter_gap = max(max_counter_gap, counter_gap)
                last_id = fr.inspection_id

                row = {
                    "index": len(captured) + len(discarded) + 1,
                    "counter": str(fr.inspection_id),
                    "counter_delta": id_delta,
                    "counter_gap": counter_gap,
                    "counter_reset": counter_reset,
                    "timestamp_us": fr.timestamp_us,
                    "seq": fr.seq,
                    "observed_at": datetime.now().isoformat(timespec="milliseconds"),
                    "values": row_vals,
                }
                if len(discarded) < warmup_frames:
                    discarded.append(row)
                else:
                    row["index"] = len(captured) + 1
                    captured.append(row)
                    if on_sample is not None:
                        on_sample(row)
                    if len(captured) >= frames:
                        break

            if len(captured) >= frames:
                break
            if stop_event is not None and stop_event.is_set():
                cancelled = True
                break
            paused = _wait_for_resume(stop_event, pause_event)
            if paused:
                deadline += paused
            if stop_event is not None and stop_event.is_set():
                cancelled = True
                break
            wait_for = min(max(0.002, interval), max(0.0, deadline - time.monotonic()))
            if wait_for <= 0:
                break
            if stop_event is not None:
                if stop_event.wait(wait_for):
                    cancelled = True
                    break
            else:
                time.sleep(wait_for)

    if cancelled:
        warnings.append("采样已取消，仅返回已采集的部分样本")
    missing_keys = [k for k in req_keys if k not in seen_keys]
    sync_key = f"{norm_shm}:inspection_id"
    if not captured and not cancelled:
        warnings.append(f"共享内存环 {norm_shm} 在超时窗口内未收到已提交帧")
    synchronization = {
        "mode": "shm_ring",
        "selection": "shm_ring",
        "sync_key": sync_key,
        "auto_source_counter": False,
        "sync_discovery": {"mode": "shm_ring", "key": sync_key, "selected": True},
        "deduplicated": True,
        "atomic": True,
        "sync_status": "exact",
        "counter_gap_count": counter_gap_count,
        "counter_gap_total": counter_gap_total,
        "max_counter_gap": max_counter_gap,
        "counter_reset_count": counter_reset_count,
        "counter_regression_unclassified": False,
        "warnings": warnings,
    }
    result = {
        "schema_version": 2,
        "base": f"shm://{norm_shm}",
        "keys": list(eff_keys),
        "sync_key": sync_key,
        "requested_frames": frames,
        "warmup_frames": warmup_frames,
        "frames_collected": len(captured),
        "raw_frames_collected": len(captured) + len(discarded),
        "polls": polls,
        "missing": missing_keys,
        "warnings": warnings,
        "synchronization": synchronization,
        "summary": _summarize_sampled_frames(eff_keys, captured),
        "discarded_frames": discarded,
        "frames": captured,
    }
    if cancelled:
        result["cancelled"] = True
    return result


def write_sample_csv(path: str | Path, result: dict[str, Any]) -> Path:
    """Write retained generic runtime samples as a deterministic wide CSV."""
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    keys = list(result.get("keys") or [])
    with target.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["index", "observed_at", "counter", "counter_delta", "counter_gap", *keys])
        for row in result.get("frames") or []:
            values = row.get("values") or {}
            writer.writerow([
                row.get("index", ""),
                row.get("observed_at", ""),
                row.get("counter", ""),
                row.get("counter_delta", ""),
                row.get("counter_gap", 0),
                *(values.get(key, "") for key in keys),
            ])
    return target


def write_sample_report(path: str | Path, result: dict[str, Any]) -> Path:
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "report_kind": "runtime_attribute_sample",
        "schema_version": result.get("schema_version", 2),
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        **result,
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def attr_sample(
    cfg: RuntimeConfig,
    keys: list[str] | None = None,
    *,
    frames: int = 10,
    sync_comp: str | None = None,
    sync_attr: str | None = None,
    sync_counter: str | None = None,
    interval: float = 0.25,
    timeout: float = 25.0,
    warmup_frames: int = 0,
    partial: bool = True,
    compact: bool = False,
    save_report: str | None = None,
    save_csv: str | None = None,
    report_dir: str | None = None,
    shm: str | None = None,
    project: str | None = None,
    url: str | None = None,
    stop_event: Any | None = None,
    pause_event: Any | None = None,
) -> CommandResult:
    """Sample runtime attributes; optional stop/pause events are cooperative.

    ``stop_event`` is checked at each poll boundary and returns the frames
    collected so far with an additive ``cancelled=True`` marker.
    ``pause_event`` (set = running, clear = paused) blocks between frames and
    resumes without counting paused observations.  Both are ``None`` by
    default, preserving the historical output shape and behaviour.
    """
    from ..shm_bundle import discover_project_shm_names, is_shm_live

    req_keys = list(keys or [])
    resolved_shm: str | None = None
    if shm is not None:
        if not shm.strip():
            raise UsageError("--shm 不能为空白")
        if shm.strip().lower() == "auto":
            if not project:
                raise UsageError("--shm auto 需要配合 --project 指定目标工程")
            cands = discover_project_shm_names(cfg, project)
            if not cands:
                raise ValidationError(f"工程 {project} 未发现 atomic-shm 共享内存脚本配置")
            resolved_shm = next((c for c in cands if is_shm_live(c)), cands[0])
        else:
            resolved_shm = shm.strip()
    elif project and not sync_comp and not sync_attr and not sync_counter:
        for cand in discover_project_shm_names(cfg, project):
            if is_shm_live(cand):
                resolved_shm = cand
                break

    if resolved_shm is not None:
        res = collect_shm_samples(
            resolved_shm,
            req_keys,
            frames=frames,
            interval=min(interval, 0.02) if interval == 0.25 else interval,
            timeout=timeout,
            warmup_frames=warmup_frames,
            stop_event=stop_event,
            pause_event=pause_event,
        )
    else:
        if not req_keys:
            raise UsageError("非 --shm 模式下必须指定至少一个 组件.属性 采样键")
        base = hc.discover_base(cfg.exe_path, url=url)
        res = collect_frame_samples(
            base,
            req_keys,
            frames=frames,
            sync_comp=sync_comp,
            sync_attr=sync_attr,
            sync_counter=sync_counter,
            interval=interval,
            timeout=timeout,
            warmup_frames=warmup_frames,
            partial=partial,
            stop_event=stop_event,
            pause_event=pause_event,
        )
    reports: dict[str, str] = {}
    if report_dir:
        report_root = Path(report_dir).resolve()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        save_report = str(report_root / f"runtime_sample_{stamp}.json") if not save_report else save_report
        save_csv = str(report_root / f"runtime_sample_{stamp}.csv") if not save_csv else save_csv
    if save_report:
        reports["json"] = str(Path(save_report).resolve())
    if save_csv:
        reports["csv"] = str(Path(save_csv).resolve())
    if reports:
        res["reports"] = reports
    if save_report:
        write_sample_report(save_report, res)
    if save_csv:
        write_sample_csv(save_csv, res)

    out_data = dict(res)
    if res.get("cancelled"):
        # Additive: only present when the caller stopped the poll early.
        out_data["partial"] = True
    if compact:
        out_data.pop("frames", None)
        out_data.pop("discarded_frames", None)

    num_lines = [
        f"  {k}: mean={st['mean']} sd={st['sd']} min={st['min']} max={st['max']} p95={st.get('p95')} (n={st['count']})"
        for k, st in res["summary"]["numeric"].items()
    ]
    cat_lines = [
        f"  {k}: {counts}"
        for k, counts in res["summary"]["categorical"].items()
    ]
    text_lines = [
        f"sample {res['frames_collected']}/{frames} frames (polls={res['polls']}, sync={res['sync_key']}):",
        *num_lines,
        *cat_lines,
    ]
    return CommandResult(
        data=out_data,
        text="\n".join(text_lines),
        partial=bool(res["missing"]) or (res["frames_collected"] < frames),
    )


def _persist_plan_dir(cfg: RuntimeConfig) -> Path:
    from .. import persist_store

    return persist_store.plan_dir(cfg)


def persist_plan_path(cfg: RuntimeConfig, project: str) -> Path:
    from .. import persist_store

    return persist_store.plan_path(cfg, project)


def queue_persist_writes(cfg: RuntimeConfig, project: str, writes: list[dict[str, Any]]) -> Path:
    """Merge online readback values into the durable, conflict-aware persist plan.

    Raises ``CorruptPersistPlan`` instead of overwriting a malformed plan, and
    keeps differing concurrent values pending under ``conflicts``.
    """
    from .. import persist_store

    return persist_store.queue_writes(cfg, project, writes)


def apply_pending_persist(cfg: RuntimeConfig, project: str) -> dict[str, Any] | None:
    """Apply committed plan entries to XML and retain anything unresolved.

    A missing project XML or a skipped/dynamic attribute keeps the entry
    pending; only entries that actually committed are removed from the plan.
    """
    from .. import persist_store

    return persist_store.apply_plan(cfg, project)


def _parse_verify_specs(verify: list[str] | None) -> list[tuple[str, str]]:
    """Parse repeatable ``组件.属性=期望值`` postflight specifications."""
    specs: list[tuple[str, str]] = []
    for raw in verify or []:
        if "=" not in raw:
            raise UsageError(f"--verify 格式应为 组件.属性=期望值，收到: {raw}")
        key, expected = raw.split("=", 1)
        key = key.strip()
        if "." not in key or not key.split(".", 1)[0] or not key.split(".", 1)[1]:
            raise UsageError(f"--verify 属性名格式应为 组件.属性=期望值，收到: {raw}")
        specs.append((key, expected))
    return specs


def _checkpoint_components(parsed: list[tuple[str, str]]) -> list[str]:
    components: list[str] = []
    for key, _ in parsed:
        comp = key.split(".", 1)[0]
        if comp not in components:
            components.append(comp)
    return components


def _try_attr_rollback(
    cfg: RuntimeConfig,
    checkpoint_id: str,
    *,
    url: str | None = None,
) -> dict[str, Any]:
    """Best-effort rollback that never hides the caller's original failure."""
    try:
        res = attr_rollback(cfg, checkpoint_id, strict=True, url=url)
        return {
            "ok": True,
            "checkpoint_id": checkpoint_id,
            "restored_count": res.data.get("restored_count"),
        }
    except Exception as exc:  # rollback failure is reported, never raised over the original
        return {
            "ok": False,
            "checkpoint_id": checkpoint_id,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _run_postflight(
    base: str,
    specs: list[tuple[str, str]],
    frames: int,
) -> dict[str, Any]:
    """Read cited attributes after a write and compare them with the expectations."""
    keys = [key for key, _ in specs]
    checks: list[dict[str, Any]] = []
    ok_all = True
    for index in range(frames):
        try:
            values = hc.get_attributes(base, keys)
        except Exception as exc:
            error_text = f"{type(exc).__name__}: {exc}"
            for key, expected in specs:
                checks.append({
                    "attribute": key,
                    "expected": expected,
                    "actual": None,
                    "ok": False,
                    "frame": index + 1,
                    "error": error_text,
                })
            ok_all = False
            break
        frame_ok = True
        for key, expected in specs:
            actual = values.get(key)
            matches = hc.values_equal(expected, actual)
            checks.append({
                "attribute": key,
                "expected": expected,
                "actual": actual,
                "ok": bool(matches),
                "frame": index + 1,
            })
            frame_ok = frame_ok and matches
        ok_all = ok_all and frame_ok
        if index + 1 < frames:
            time.sleep(0.05)
    return {"ok": bool(ok_all), "checks": checks, "frames": frames}


def attr_set(
    cfg: RuntimeConfig,
    pairs: list[str],
    *,
    strict: bool = False,
    persist: bool = False,
    project: str | None = None,
    url: str | None = None,
    checkpoint: bool = False,
    rollback_on_failure: bool = False,
    verify: list[str] | None = None,
    verify_frames: int = 1,
    rollback_on_postflight_failure: bool = False,
) -> CommandResult:
    parsed: list[tuple[str, str]] = []
    for raw in pairs:
        if "=" not in raw:
            raise UsageError(f"写入格式应为 组件.属性=值，收到: {raw}")
        k, v = raw.split("=", 1)
        if "." not in k or not k.split(".", 1)[0] or not k.split(".", 1)[1]:
            raise UsageError(f"属性名格式应为 组件.属性=值，收到: {raw}")
        parsed.append((k, v))
    verify_specs = _parse_verify_specs(verify)
    if verify_frames < 1:
        raise UsageError("--verify-frames 必须大于等于 1")

    base = hc.discover_base(cfg.exe_path, url=url)
    # Resolve the persist target *before* any host write or checkpoint: failing
    # to identify the project must not leave an unqueued modification behind.
    persist_project: str | None = None
    if persist:
        persist_project = (project or "").strip()
        if not persist_project:
            try:
                cur = hc.get_attributes(base, ["组件管理器.当前工程名称"])
                persist_project = str(cur.get("组件管理器.当前工程名称") or "").strip()
            except Exception as exc:
                raise ValidationError(
                    f"使用 --persist 时无法识别当前工程名，请显式传入 --project: {exc}",
                    details={"project": project, "attribute": "组件管理器.当前工程名称", "error": str(exc)},
                ) from exc
        if not persist_project:
            raise ValidationError(
                "使用 --persist 时无法识别当前工程名，请显式传入 --project",
                details={"project": project, "attribute": "组件管理器.当前工程名称"},
            )

    checkpoint_info: dict[str, Any] | None = None
    checkpoint_id: str | None = None
    if checkpoint:
        components = _checkpoint_components(parsed)
        cp = attr_checkpoint(cfg, components, url=url)
        checkpoint_id = str(cp.data.get("checkpoint_id") or "") or None
        checkpoint_info = {
            "checkpoint_id": checkpoint_id,
            "path": cp.data.get("path"),
            "components": components,
            "count": cp.data.get("count"),
        }

    try:
        res = hc.set_attributes_verified(base, parsed, strict=strict)
    except Exception as exc:
        if isinstance(exc, CliError):
            if checkpoint_info is not None:
                exc.details.setdefault("checkpoint", checkpoint_info)
            if rollback_on_failure and checkpoint_id:
                rollback = _try_attr_rollback(cfg, checkpoint_id, url=url)
                exc.details["rollback"] = rollback
                if rollback.get("ok"):
                    # The host was modified and then restored: report mismatch,
                    # never "unchanged".
                    exc.details["write_state"] = "mismatch"
        raise
    res["persisted_to_xml"] = False
    res["persist_queued"] = False
    res["effect_tier"] = "applied_to_host_runtime"
    res["scope_states"] = {"runtime": "verified", "disk": "unchanged"}
    if checkpoint_info is not None:
        res["checkpoint"] = checkpoint_info
        if checkpoint_id:
            res["checkpoint_id"] = checkpoint_id
        res["checkpoint_components"] = list(checkpoint_info["components"])

    if verify_specs:
        postflight = _run_postflight(base, verify_specs, verify_frames)
        res["postflight"] = postflight
        if not postflight["ok"]:
            failures = [c for c in postflight["checks"] if not c["ok"]][:6]
            detail = "; ".join(
                f"{c['attribute']} 期望={c['expected']} 实际={c['actual']}" for c in failures
            )
            if rollback_on_postflight_failure:
                res["rollback"] = (
                    _try_attr_rollback(cfg, checkpoint_id, url=url)
                    if checkpoint_id
                    else {"ok": False, "reason": "no_checkpoint"}
                )
            raise ValidationError(
                f"postflight 校验失败: {detail}",
                details=dict(res),
                partial=True,
            )

    if persist:
        try:
            plan_file = queue_persist_writes(cfg, str(persist_project), res["writes"])
        except CliError as exc:
            # The host write already succeeded; keep the receipt instead of
            # losing it with the queue failure.
            exc.details.setdefault("writes", res["writes"])
            exc.details.setdefault("effect_tier", res["effect_tier"])
            exc.details.setdefault("persist_project", Path(str(persist_project)).stem)
            exc.partial = True
            raise
        except OSError as exc:
            raise RuntimeFailure(
                f"在线写入已生效，但持久化计划入队失败: {exc}",
                details={
                    "writes": res["writes"],
                    "effect_tier": res["effect_tier"],
                    "persist_project": Path(str(persist_project)).stem,
                },
                partial=True,
            ) from exc
        res["persist_queued"] = True
        res["persist_project"] = Path(str(persist_project)).stem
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
    raw_txt = read_stdin_text("cmd JSON") if str(cmd_json or "").strip() == "-" else str(cmd_json or "").strip()
    if not raw_txt:
        raise UsageError("请提供命令 JSON 字符串（或传 `-` 从 stdin 读取）")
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


def _apply_image_transform(
    raw_img_bytes: bytes,
    actual_fmt: str,
    parsed_crop: tuple[int, int, int, int] | None,
    scale: float | None,
) -> tuple[bytes, int, int, dict[str, Any] | None]:
    """Crop/scale encoded image bytes cleanly when requested, returning (bytes, width, height, meta)."""
    import io
    from PIL import Image

    with Image.open(io.BytesIO(raw_img_bytes)) as im:
        if parsed_crop is None and scale is None:
            return raw_img_bytes, im.width, im.height, None
        work = im
        applied_crop: list[int] | None = None
        if parsed_crop is not None:
            cx1, cy1, cx2, cy2 = parsed_crop
            cx1 = max(0, min(work.width - 1, cx1))
            cy1 = max(0, min(work.height - 1, cy1))
            cx2 = max(cx1 + 1, min(work.width, cx2))
            cy2 = max(cy1 + 1, min(work.height, cy2))
            work = work.crop((cx1, cy1, cx2, cy2))
            applied_crop = [cx1, cy1, cx2, cy2]
        if scale is not None and abs(scale - 1.0) > 1e-6:
            nw = max(1, int(round(work.width * scale)))
            nh = max(1, int(round(work.height * scale)))
            work = work.resize((nw, nh), Image.Resampling.BILINEAR)
        out_w, out_h = work.size
        buf = io.BytesIO()
        save_fmt = "PNG" if actual_fmt == "png" else "JPEG"
        work.save(buf, format=save_fmt)
        return buf.getvalue(), out_w, out_h, {"crop": applied_crop, "scale": scale}


def _snap_shm(
    cfg: RuntimeConfig,
    comp: str,
    shm: str,
    *,
    attrs: list[str] | None = None,
    out: str | None = None,
    png: bool = False,
    compact: bool = False,
    parsed_crop: tuple[int, int, int, int] | None = None,
    scale: float | None = None,
    shape_only: bool = False,
) -> CommandResult:
    from ..shm_bundle import ShmRingReader, encode_png_bytes, normalize_shm_name

    norm_shm = normalize_shm_name(shm)
    comp_label = comp.strip() or shm.strip()
    try:
        with ShmRingReader(norm_shm) as reader:
            frame = reader.read_latest()
    except FileNotFoundError as exc:
        raise ValidationError(f"共享内存尚未就绪: {norm_shm}") from exc
    if frame is None:
        raise ValidationError(f"共享内存无已提交帧: {norm_shm}")

    explicit_attrs = attrs is not None
    if attrs is not None:
        attr_values = {k: frame.metrics.get(k) for k in attrs}
        unavailable = [k for k in attrs if k not in frame.metrics]
    else:
        attr_values = dict(frame.metrics)
        unavailable = []

    image_data: dict[str, Any] | None = None
    if not shape_only:
        out_bytes = encode_png_bytes(frame.width, frame.height, frame.bpp, frame.pixels)
        actual_fmt = "png"
        out_w, out_h = frame.width, frame.height
        transform_meta: dict[str, Any] | None = None
        if parsed_crop is not None or scale is not None:
            out_bytes, out_w, out_h, transform_meta = _apply_image_transform(
                out_bytes, actual_fmt, parsed_crop, scale
            )
        safe_comp = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in comp_label) or "shm"
        target_path = Path(out).resolve() if out else (cfg.state_dir / "snaps" / f"{safe_comp}_shm.{actual_fmt}").resolve()
        if png and actual_fmt == "jpg":
            target_path = target_path.with_suffix(".jpg")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(out_bytes)
        image_data = {
            "path": str(target_path),
            "attribute": "AOIBuff",
            "width": out_w,
            "height": out_h,
            "bytes": len(out_bytes),
            "format": actual_fmt,
            "lossless": True,
            "sha256": hashlib.sha256(out_bytes).hexdigest(),
            "source": "shm_ring",
            "atomic": True,
            "sync_status": "exact",
        }
        if transform_meta is not None:
            image_data["transform"] = transform_meta

    frame_identity: dict[str, Any] = {
        "id": f"vcli-atomic-{frame.shm_name}:{frame.inspection_id}",
        "kind": "native",
        "tier": "native_atomic",
        "confidence": "high",
        "native": True,
        "atomic": True,
        "sync_status": "exact",
        "verified": True,
        "inspection_id": frame.inspection_id,
        "timestamp_us": frame.timestamp_us,
        "seq": frame.seq,
        "slot_index": frame.slot_index,
        "shm_name": frame.shm_name,
    }
    if explicit_attrs and unavailable:
        raise ValidationError(
            "snap 未满足数据要求: requested_attributes_unavailable",
            details={
                "base": f"shm://{frame.shm_name}",
                "component": comp_label,
                "fresh": True,
                "frame_identity": frame_identity,
                "attrs": attr_values,
                "image": image_data,
                "failure": {"phase": "attributes", "reason": "requested_attributes_unavailable", "attributes": unavailable},
            },
            partial=bool(image_data or any(v is not None for v in attr_values.values())),
        )
    if compact:
        compact_identity = {
            k: frame_identity[k]
            for k in ("id", "kind", "tier", "confidence", "verified", "atomic", "sync_status", "inspection_id")
        }
        compact_data: dict[str, Any] = {
            "component": comp_label,
            "fresh": True,
            "frame_identity": compact_identity,
            "attrs": attr_values,
            "image": image_data,
        }
        img_desc = (image_data.get("path") or "<shape-only>") if image_data else None
        return CommandResult(data=compact_data, text=f"snap {comp_label} (shm): atomic=True, inspection_id={frame.inspection_id}, image={img_desc}")

    result_data = {
        "base": f"shm://{frame.shm_name}",
        "component": comp_label,
        "fresh": True,
        "frame_identity": frame_identity,
        "attrs": attr_values,
        "image": image_data,
        "image_diagnostics": None,
        "failure": None,
    }
    img_desc = (image_data.get("path") or "<shape-only>") if image_data else None
    return CommandResult(data=result_data, text=f"snap {comp_label} (shm): atomic=True, inspection_id={frame.inspection_id}, image={img_desc}")


def snap(
    cfg: RuntimeConfig,
    comp: str = "",
    *,
    attrs: list[str] | None = None,
    image_attr: str | None = None,
    out: str | None = None,
    png: bool = False,
    wait: float = 0.0,
    sync_comp: str | None = None,
    compact: bool = False,
    crop: str | None = None,
    scale: float | None = None,
    full_shape: bool = False,
    shape_only: bool = False,
    shm: str | None = None,
    project: str | None = None,
    url: str | None = None,
) -> CommandResult:
    if image_attr is not None and not image_attr.strip():
        raise UsageError("--image 不能为空白")
    if out is not None and not out.strip():
        raise UsageError("--out 不能为空白")
    if wait < 0:
        raise UsageError("--wait 不能为负数")
    if scale is not None and scale <= 0:
        raise UsageError("--scale 必须大于 0")
    parsed_crop: tuple[int, int, int, int] | None = None
    if crop is not None:
        from .. import template_mem as tm

        parsed_crop = tm.parse_bbox(crop)
    eff_shm = shm
    if eff_shm is not None:
        if not eff_shm.strip():
            raise UsageError("--shm 不能为空白")
        if eff_shm.strip().lower() == "auto":
            if not project:
                raise UsageError("--shm auto 需要配合 --project")
            from ..shm_bundle import discover_project_shm_names, is_shm_live

            cands = discover_project_shm_names(cfg, project)
            if not cands:
                raise ValidationError(f"工程 {project} 未发现 atomic-shm 共享内存脚本配置")
            eff_shm = next((c for c in cands if is_shm_live(c)), cands[0])
        return _snap_shm(
            cfg,
            comp,
            eff_shm,
            attrs=attrs,
            out=out,
            png=png,
            compact=compact,
            parsed_crop=parsed_crop,
            scale=scale,
            shape_only=shape_only,
        )
    if not (comp or "").strip() and project:
        from ..shm_bundle import discover_project_shm_names, is_shm_live

        for cand in discover_project_shm_names(cfg, project):
            if is_shm_live(cand):
                return _snap_shm(
                    cfg,
                    comp,
                    cand,
                    attrs=attrs,
                    out=out,
                    png=png,
                    compact=compact,
                    parsed_crop=parsed_crop,
                    scale=scale,
                    shape_only=shape_only,
                )
    if not (comp or "").strip():
        raise UsageError("snap 需要提供目标组件名（或传 --shm <共享内存名>）")

    base = hc.discover_base(cfg.exe_path, url=url)
    info = hc.get_component_info(base, comp, allow_duplicates=True)
    available = [row["name"] for row in info["attributes"]]

    explicit_attrs = attrs is not None
    req_attrs = list(attrs) if attrs is not None else [a for a in DEFAULT_SNAP_ATTRS if a in available]
    present_attrs = [a for a in req_attrs if a in available]
    missing_attrs = [a for a in req_attrs if a not in available]

    sync_name = sync_comp or comp
    sync_info = info if sync_name == comp else hc.get_component_info(base, sync_name, allow_duplicates=True)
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
    fmts = ["jpg"]
    if png:
        fmts = ["png"] if nc.is_native_url(base) else ["BGR24", "MONO8", "jpg"]
    log_before = _log_size(cfg) if candidates else 0
    for cand in candidates:
        for fmt in fmts:
            payload = hc.get_image(base, f"{comp}.{cand}", out_fmt=fmt, full_shape=full_shape, shape_only=shape_only)
            if payload is None:
                continue
            if shape_only:
                image_data = {
                    "attribute": cand,
                    "width": payload.width,
                    "height": payload.height,
                    "shape_only": True,
                    "source": getattr(payload, "source", "native_component_result"),
                    "atomic": bool(getattr(payload, "atomic", False)),
                    "sync_status": getattr(payload, "sync_status", "unverified"),
                }
                if getattr(payload, "shapes", None) is not None:
                    image_data["shapes"] = payload.shapes
                break
            out_bytes = payload.raw_bytes
            actual_fmt = fmt
            lossless = fmt in ("BGR24", "MONO8", "png")
            if fmt in ("BGR24", "MONO8"):
                channels = 3 if fmt == "BGR24" else 1
                out_bytes = _encode_png(payload.width, payload.height, channels, payload.raw_bytes)
                actual_fmt = "png"
            out_w, out_h = payload.width, payload.height
            transform_meta: dict[str, Any] | None = None
            if parsed_crop is not None or scale is not None:
                out_bytes, out_w, out_h, transform_meta = _apply_image_transform(
                    out_bytes, actual_fmt, parsed_crop, scale
                )
            target_path = Path(out).resolve() if out else (cfg.state_dir / "snaps" / f"{comp}_{cand}.{actual_fmt}").resolve()
            if png and actual_fmt == "jpg":
                target_path = target_path.with_suffix(".jpg")
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_bytes(out_bytes)
            image_data = {
                "path": str(target_path),
                "attribute": cand,
                "width": out_w,
                "height": out_h,
                "bytes": len(out_bytes),
                "format": actual_fmt,
                "lossless": lossless,
                "sha256": hashlib.sha256(out_bytes).hexdigest(),
                "source": getattr(payload, "source", "webapi_component_image"),
                "atomic": bool(getattr(payload, "atomic", False)),
                "sync_status": getattr(payload, "sync_status", "unverified"),
            }
            if getattr(payload, "shapes", None) is not None:
                image_data["shapes"] = payload.shapes
            if transform_meta is not None:
                image_data["transform"] = transform_meta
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
            "image_sha256": image_data.get("sha256") or json.dumps(image_data.get("shapes") or {}, ensure_ascii=False, sort_keys=True),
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
        hints: list[str] = []
        reason = failure.get("reason")
        if reason in ("no_sync_counter", "no_counter_change"):
            hints.append(f"python -m vision_cli snap {comp} --wait 0 --out <out.jpg> --json")
            if reason == "no_counter_change":
                hints.append("python -m vision_cli host state --json")
        result_data["next_actions"] = hints
        raise ValidationError(
            f"snap 未满足数据要求: {failure['reason']}",
            details=result_data,
            partial=bool(image_data or any(v is not None for v in attr_values.values())),
        )
    if compact:
        compact_identity = {
            k: result_data["frame_identity"][k]
            for k in ("id", "kind", "tier", "confidence", "verified", "primary_delta")
        }
        compact_data: dict[str, Any] = {
            "component": comp,
            "fresh": fresh,
            "frame_identity": compact_identity,
            "attrs": attr_values,
            "image": image_data,
        }
        if info.get("duplicate_names"):
            compact_data["duplicate_attr_names"] = info["duplicate_names"]
        img_desc = (image_data.get("path") or "<shape-only>") if image_data else None
        lines = [f"snap {comp}: fresh={fresh}, attrs={len(attr_values)}, image={img_desc}"]
        return CommandResult(data=compact_data, text="\n".join(lines))
    img_desc = (image_data.get("path") or "<shape-only>") if image_data else None
    lines = [f"snap {comp}: fresh={fresh}, attrs={len(attr_values)}, image={img_desc}"]
    return CommandResult(data=result_data, text="\n".join(lines))


_CHECKPOINT_SKIP_ATTRS = frozenset({
    "处理帧数", "检测总数", "发送帧数", "采集帧数", "输入帧数", "帧率fps", "总处理时间", "错误对象列表", "是否合格", "当前帧",
})


def attr_checkpoint(
    cfg: RuntimeConfig,
    targets: list[str],
    *,
    name: str | None = None,
    project: str | None = None,
    url: str | None = None,
) -> CommandResult:
    """Snapshot live WebApi attributes for specified components or ``Comp.Attr`` keys before tuning."""
    if not targets:
        raise UsageError("checkpoint 至少需要指定一个组件名或 组件.属性 键")
    base = hc.discover_base(cfg.exe_path, url=url)
    if hc.edge_request.get():
        from ..edge_monitor import PROJECT, check_project
        check_project(project or "", hc.get_attributes(base, [PROJECT]))
    resolved_project = project
    if not resolved_project:
        try:
            resolved_project = str(hc.get_attributes(base, ["组件管理器.当前工程名称"]).get("组件管理器.当前工程名称") or "").strip() or None
        except Exception:
            resolved_project = None

    snap_pairs: dict[str, str] = {}
    for target in targets:
        raw = target.strip()
        if not raw:
            continue
        if "." in raw:
            vals = hc.get_attributes(base, [raw])
            if vals.get(raw) is not None:
                snap_pairs[raw] = str(vals[raw])
        else:
            info = hc.get_component_info(base, raw, allow_duplicates=True)
            for row in info["attributes"]:
                aname = str(row["name"])
                atype = row.get("type")
                if row.get("output") or row.get("readonly"):
                    continue
                if aname in _CHECKPOINT_SKIP_ATTRS or aname.endswith("图像") or atype == 10:
                    continue
                val = row.get("value")
                if val is not None:
                    snap_pairs[f"{raw}.{aname}"] = str(val)

    if not snap_pairs:
        raise ValidationError("未能捕获任何可回滚的标量属性值")

    import re as _re

    cp_dir = (cfg.state_dir / "checkpoints").resolve()
    cp_dir.mkdir(parents=True, exist_ok=True)
    proj_slug = _re.sub(r'[\\/:*?"<>|\s]+', "_", Path(resolved_project).stem if resolved_project else "runtime").strip("._") or "runtime"
    tag_slug = _re.sub(r'[\\/:*?"<>|\s]+', "_", (name or "ckpt").strip()).strip("._") or "ckpt"
    cp_id = f"{proj_slug}_{time.strftime('%Y%m%d_%H%M%S')}_{tag_slug}"
    cp_path = cp_dir / f"{cp_id}.json"
    payload = {
        "checkpoint_id": cp_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "project": Path(resolved_project).stem if resolved_project else None,
        "base": base,
        "targets": list(targets),
        "count": len(snap_pairs),
        "attrs": snap_pairs,
    }
    cp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return CommandResult(
        data={"checkpoint_id": cp_id, "path": str(cp_path), "count": len(snap_pairs), "project": payload["project"], "attrs": snap_pairs},
        text=f"已创建参数检查点: {cp_id} ({len(snap_pairs)} 项属性 -> {cp_path})",
    )


def attr_rollback(
    cfg: RuntimeConfig,
    checkpoint: str,
    *,
    strict: bool = True,
    url: str | None = None,
    expected_project: str | None = None,
) -> CommandResult:
    """Restore online attributes from a saved checkpoint ID or JSON file with strict readback."""
    raw = (checkpoint or "").strip()
    if not raw:
        raise UsageError("请指定检查点 ID 或 JSON 文件路径")
    cand = Path(raw)
    if not cand.is_file():
        if not raw.endswith(".json"):
            cand = (cfg.state_dir / "checkpoints" / f"{raw}.json").resolve()
        else:
            cand = (cfg.state_dir / "checkpoints" / raw).resolve()
    if not cand.is_file():
        raise UsageError(f"未找到参数检查点: {raw}")
    try:
        loaded = json.loads(cand.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"检查点 JSON 读取失败: {exc}") from exc
    attrs_obj = loaded.get("attrs") if isinstance(loaded, dict) else None
    if not isinstance(attrs_obj, dict) or not attrs_obj:
        raise ValidationError(f"检查点无有效属性表: {cand}")

    if expected_project is not None:
        from ..edge_monitor import PROJECT, check_project
        if not expected_project or cand.resolve().parent != (cfg.state_dir / "checkpoints").resolve():
            raise ValidationError("请选择当前实例的检查点")
        check_project(expected_project, {PROJECT: loaded.get("project")})
        base = hc.edge_base(cfg.exe_path, cfg)
        check_project(expected_project, hc.get_attributes(base, [PROJECT]))
    else:
        base = hc.discover_base(cfg.exe_path, url=url or loaded.get("base"))
    pairs = [(str(k), str(v)) for k, v in attrs_obj.items()]
    res = hc.set_attributes_verified(base, pairs, strict=strict)
    res["checkpoint_id"] = loaded.get("checkpoint_id") or cand.stem
    res["checkpoint_path"] = str(cand)
    res["restored_count"] = len(pairs)
    return CommandResult(
        data=res,
        text=f"已回滚参数检查点 {res['checkpoint_id']}: 恢复并校验 {len(pairs)} 项属性",
    )


def attr_checkpoint_list(
    cfg: RuntimeConfig,
    *,
    project: str | None = None,
    limit: int = 30,
) -> CommandResult:
    """List saved online parameter checkpoints under `<state_dir>/checkpoints/`."""
    if limit <= 0:
        raise UsageError("--limit 必须大于 0")
    cp_dir = (cfg.state_dir / "checkpoints").resolve()
    proj_cf = Path(project).stem.casefold() if project else None
    rows: list[dict[str, Any]] = []
    if cp_dir.is_dir():
        files = sorted(cp_dir.glob("*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for p in files:
            try:
                loaded = json.loads(p.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(loaded, dict):
                continue
            p_proj = str(loaded.get("project") or "").strip() or None
            if proj_cf and (p_proj or "").casefold() != proj_cf:
                continue
            rows.append({
                "checkpoint_id": str(loaded.get("checkpoint_id") or p.stem),
                "project": p_proj,
                "created_at": loaded.get("created_at"),
                "count": int(loaded.get("count") or len(loaded.get("attrs") or {})),
                "size_bytes": p.stat().st_size,
                "path": str(p),
            })
            if len(rows) >= limit:
                break
    lines = [
        f"{r['checkpoint_id']:36s} proj={r['project'] or '-':16s} attrs={r['count']:3d} at={r['created_at'] or '-'}"
        for r in rows
    ]
    return CommandResult(
        data={"checkpoints_dir": str(cp_dir), "count": len(rows), "checkpoints": rows},
        text="\n".join(lines) or "(暂无在线参数检查点)",
    )


def attr_checkpoint_del(
    cfg: RuntimeConfig,
    checkpoint: str | None = None,
    *,
    keep_last: int | None = None,
    project: str | None = None,
    apply: bool = False,
) -> CommandResult:
    """Delete one checkpoint by ID/path or prune older ones with `--keep-last N` (preview by default)."""
    if bool(checkpoint) == (keep_last is not None):
        raise UsageError("请指定单个检查点 ID，或传 `--keep-last N`（二者选一）")
    cp_dir = (cfg.state_dir / "checkpoints").resolve()
    targets: list[Path] = []
    if checkpoint:
        raw = checkpoint.strip()
        cand = Path(raw)
        if not cand.is_file():
            cand = (cp_dir / (raw if raw.endswith(".json") else f"{raw}.json")).resolve()
        if not cand.is_file():
            raise UsageError(f"未找到参数检查点: {checkpoint}")
        targets = [cand]
    else:
        assert keep_last is not None
        if keep_last < 0:
            raise UsageError("--keep-last 不能为负数")
        proj_cf = Path(project).stem.casefold() if project else None
        if cp_dir.is_dir():
            matched: list[Path] = []
            for p in sorted(cp_dir.glob("*.json"), key=lambda f: f.stat().st_mtime_ns, reverse=True):
                if proj_cf:
                    try:
                        loaded = json.loads(p.read_text(encoding="utf-8-sig"))
                        if str(loaded.get("project") or "").casefold() != proj_cf:
                            continue
                    except (OSError, ValueError):
                        continue
                matched.append(p)
            targets = matched[keep_last:]

    removed_ids = [p.stem for p in targets]
    if apply:
        for p in targets:
            if p.is_file():
                p.unlink()

    verb = "已删除" if apply else "预览删除"
    return CommandResult(
        data={
            "checkpoints_dir": str(cp_dir),
            "count": len(removed_ids),
            "checkpoint_ids": removed_ids,
            "applied": bool(apply),
            "effect_tier": "applied_to_disk" if apply else "previewed",
            "persisted_to_disk": bool(apply),
        },
        text=f"{verb}参数检查点: {len(removed_ids)} 个",
    )
