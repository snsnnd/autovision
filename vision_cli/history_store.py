"""Append-only CLI usage journal (`<state_dir>/history/events.jsonl`) and query helpers."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from .config import RuntimeConfig
from .errors import UsageError

_WRITE_LOCK = threading.Lock()
_MAX_FILE_BYTES = 5 * 1024 * 1024
_SKIP_OPS = frozenset({
    "history.list",
    "history.show",
    "history.stats",
    "history.clear",
    "daemon.run",
})
_MUTATING_OPS = frozenset({
    "attr.set",
    "attr.cmd",
    "attr.rollback",
    "cam.nic_set",
    "cam.configure",
    "daemon.start",
    "daemon.stop",
    "collect.start",
    "collect.stop",
    "collect.once",
    "host.start",
    "host.stop",
    "host.login",
    "host.open",
    "host.eval",
    "buffer.pin",
    "buffer.unpin",
    "buffer.ingest",
    "buffer.collage",
    "algo.template_make",
    "memo.set",
    "hub.auth",
    "hub.publish",
    "hub.pull",
    "hub.deps_publish",
    "hub.deps_sync",
    "hub.runner_register",
    "hub.deploy",
    "hub.remote_diagnose",
    "hub.job_cancel",
    "hub.field_deploy",
    "hub.release_publish",
    "hub.env_create",
    "hub.env_update",
    "hub.env_delete",
    "hub.release_deploy",
    "hub.deployment_rollback",
    "hub.deployment_cancel",
    "hub.deployment_reconcile",
})


def history_dir(cfg: RuntimeConfig) -> Path:
    return cfg.state_dir / "history"


def events_path(cfg: RuntimeConfig) -> Path:
    return history_dir(cfg) / "events.jsonl"


def _archive_path(cfg: RuntimeConfig) -> Path:
    return history_dir(cfg) / "events.1.jsonl"


def new_trace_id() -> str:
    return f"tr_{uuid.uuid4().hex[:12]}"


def _new_event_id() -> str:
    return f"evt_{uuid.uuid4().hex[:12]}"


def _sanitize_argv(argv: Sequence[str] | None) -> list[str]:
    out: list[str] = []
    skip_next = False
    for tok in argv or ():
        s = str(tok)
        if skip_next:
            skip_next = False
            continue
        if s in ("--bin-dir", "--project-dir", "--state-dir"):
            skip_next = True
            continue
        if any(s.startswith(p + "=") for p in ("--bin-dir", "--project-dir", "--state-dir")):
            continue
        if s in ("--token", "--password", "--runner-token"):
            out.append(s)
            out.append("***")
            skip_next = True
            continue
        if s.startswith(("--token=", "--password=", "--runner-token=")):
            key = s.split("=", 1)[0]
            out.append(f"{key}=***")
            continue
        if len(s) > 160:
            s = s[:157] + "..."
        out.append(s)
        if len(out) >= 32:
            break
    return out


def _infer_project_and_comp(
    op: str,
    args: Any,
    data: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    proj: Any = (
        data.get("project")
        or data.get("active_project")
        or getattr(args, "project", None)
        or getattr(args, "project_override", None)
        or getattr(args, "project_a", None)
    )
    if not proj and isinstance(data.get("path"), str) and data["path"].lower().endswith(".xml"):
        if op.startswith(("project.", "comp.", "tool.", "route.", "script.", "algo.", "diagnose")):
            proj = Path(data["path"]).stem

    comp: Any = (
        data.get("component")
        or getattr(args, "comp", None)
        or getattr(args, "comp_flag", None)
        or getattr(args, "tool_instance", None)
    )
    return (str(proj).strip() or None) if proj else None, (str(comp).strip() or None) if comp else None


def _is_mutating(op: str, rc: int, data: Mapping[str, Any]) -> bool:
    if data.get("applied") is True:
        return True
    tier = str(data.get("effect_tier") or "")
    if tier in ("applied_to_disk", "applied_to_host_runtime", "applied_to_host_runtime_queued_persist"):
        return True
    if op == "flow.run":
        if int(data.get("steps_mutating") or 0) > 0:
            return True
        for row in data.get("results") or ():
            if isinstance(row, Mapping):
                sub_data = row.get("data") if isinstance(row.get("data"), Mapping) else {}
                sub_op = str(row.get("op") or "")
                if sub_data.get("applied") is True or (sub_op in _MUTATING_OPS and row.get("ok")):
                    return True
        return False
    return op in _MUTATING_OPS and rc == 0


def estimate_json_bytes(payload: Mapping[str, Any], *, compact: bool = False) -> int:
    try:
        if compact:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        else:
            raw = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        return len(raw.encode("utf-8"))
    except Exception:
        return 0


def record_event(
    cfg: RuntimeConfig,
    *,
    op: str,
    dispatch: str,
    argv: Sequence[str] | None = None,
    args: Any = None,
    returncode: int = 0,
    phase: str = "ok",
    data: Mapping[str, Any] | None = None,
    error: str | None = None,
    duration_ms: float = 0.0,
    output_bytes: int = 0,
    trace_id: str | None = None,
    parent_event_id: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Append one compact structured event to `<state_dir>/history/events.jsonl` safely.

    ``extra`` is an optional backward-compatible extension: callers that omit it
    get exactly the previous event schema.  When supplied, its contents are copied
    verbatim into the event's ``extra`` object (and ``extra["external"] is True``
    also promotes a top-level ``external`` flag for read-only consumers).
    """
    if op in _SKIP_OPS:
        return None
    if os.environ.get("VCLI_DISABLE_HISTORY") == "1":
        return None

    data_map: Mapping[str, Any] = data if isinstance(data, Mapping) else {}
    proj, comp = _infer_project_and_comp(op, args, data_map)
    resolved_trace = trace_id or (str(data_map.get("trace_id")) if data_map.get("trace_id") else None)
    rc = int(returncode)
    err_txt = str(error).strip() if error else None
    if err_txt and len(err_txt) > 240:
        err_txt = err_txt[:237] + "..."

    event: dict[str, Any] = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "ts_epoch": round(time.time(), 3),
        "event_id": _new_event_id(),
        "op": op,
        "dispatch": dispatch,
        "argv": _sanitize_argv(argv),
        "ok": rc == 0,
        "returncode": rc,
        "phase": str(phase if rc != 0 else "ok"),
        "mutating": _is_mutating(op, rc, data_map),
        "duration_ms": round(float(duration_ms), 2),
        "output_bytes": int(output_bytes),
    }
    if resolved_trace:
        event["trace_id"] = resolved_trace
    if parent_event_id:
        event["parent_event_id"] = parent_event_id
    if proj:
        event["project"] = proj
    if comp:
        event["component"] = comp
    if err_txt:
        event["error"] = err_txt
    if "applied" in data_map:
        event["applied"] = bool(data_map["applied"])
    if data_map.get("effect_tier"):
        event["effect_tier"] = str(data_map["effect_tier"])
    if data_map.get("backup_dir"):
        event["backup_dir"] = str(data_map["backup_dir"])
    if data_map.get("checkpoint_id"):
        event["checkpoint_id"] = str(data_map["checkpoint_id"])
    if isinstance(extra, Mapping):
        extra_map = dict(extra)
        if extra_map:
            event["extra"] = extra_map
            if extra_map.get("external") is True:
                event["external"] = True
            # Safe promotion of a few small, query-relevant keys so read-only
            # consumers can filter without parsing the whole ``extra`` object.
            for key in ("source", "snapshot_dir", "changed_files", "parameter_diff", "diff_summary"):
                if key in extra_map and key not in event:
                    event[key] = extra_map[key]

    path = events_path(cfg)
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
    try:
        with _WRITE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_file() and path.stat().st_size >= _MAX_FILE_BYTES:
                arch = _archive_path(cfg)
                if arch.exists():
                    arch.unlink()
                path.replace(arch)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        return None
    return event


def _read_all_events(cfg: RuntimeConfig) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in (_archive_path(cfg), events_path(cfg)):
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw_line in text.splitlines():
            s = raw_line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


def query_events(
    cfg: RuntimeConfig,
    *,
    project: str | None = None,
    op: str | None = None,
    trace_id: str | None = None,
    mutating_only: bool = False,
    errors_only: bool = False,
    since_hours: float | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    if limit <= 0:
        raise UsageError("--limit 必须大于 0")
    if since_hours is not None and since_hours <= 0:
        raise UsageError("--since-hours 必须大于 0")
    events = _read_all_events(cfg)
    cutoff = (time.time() - float(since_hours) * 3600.0) if since_hours is not None else None
    proj_cf = project.strip().casefold() if project else None
    op_cf = op.strip().casefold() if op else None

    matched: list[dict[str, Any]] = []
    for ev in reversed(events):
        if cutoff is not None and float(ev.get("ts_epoch") or 0.0) < cutoff:
            continue
        if proj_cf and str(ev.get("project") or "").casefold() != proj_cf:
            continue
        if op_cf and op_cf not in str(ev.get("op") or "").casefold():
            continue
        if trace_id and str(ev.get("trace_id") or "") != trace_id:
            continue
        if mutating_only and not ev.get("mutating"):
            continue
        if errors_only and ev.get("ok", True):
            continue
        matched.append(ev)
        if len(matched) >= limit:
            break
    return matched


def find_event_or_trace(cfg: RuntimeConfig, identifier: str) -> dict[str, Any]:
    target = (identifier or "").strip()
    if not target:
        raise UsageError("请提供 event_id 或 trace_id")
    events = _read_all_events(cfg)
    if target.startswith("tr_"):
        tr_events = [e for e in events if str(e.get("trace_id") or "") == target]
        if not tr_events:
            raise UsageError(f"未找到 trace_id={target!r} 的记录")
        return {"kind": "trace", "trace_id": target, "count": len(tr_events), "events": tr_events}

    found = next((e for e in reversed(events) if str(e.get("event_id") or "") == target), None)
    if found is None:
        raise UsageError(f"未找到 event_id={target!r} 的记录")
    out: dict[str, Any] = {"kind": "event", "event": found}
    tid = found.get("trace_id")
    if tid:
        siblings = [e for e in events if str(e.get("trace_id") or "") == str(tid)]
        out["trace_events"] = siblings
    return out


def _percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile over a non-empty sample (stdlib only)."""
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (float(pct) / 100.0)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    frac = rank - low
    return ordered[low] + (ordered[high] - ordered[low]) * frac


def _op_metrics(row: Mapping[str, Any]) -> dict[str, Any]:
    """Build the additive per-operation performance record from collected samples."""
    durations = list(row.get("durations") or [])
    sizes = list(row.get("sizes") or [])
    count = int(row.get("count") or 0)
    total_ms = float(sum(durations))
    total_bytes = int(sum(sizes))
    mean_ms = round(total_ms / count, 2) if count else 0.0
    mean_bytes = round(total_bytes / count, 2) if count else 0.0
    return {
        # Existing top_ops fields keep their names/types.
        "op": row.get("op"),
        "count": count,
        "errors": int(row.get("errors") or 0),
        "avg_ms": mean_ms,
        "total_bytes": total_bytes,
        # Additive performance fields.
        "mutating": int(row.get("mutating") or 0),
        "total_ms": round(total_ms, 2),
        "mean_ms": mean_ms,
        "p50_ms": round(_percentile(durations, 50), 2),
        "p95_ms": round(_percentile(durations, 95), 2),
        "mean_bytes": mean_bytes,
        "p95_bytes": round(_percentile(sizes, 95), 2),
    }


def compute_stats(cfg: RuntimeConfig, *, since_hours: float | None = None, top_n: int = 10) -> dict[str, Any]:
    """Summarize usage counts plus per-operation latency and output-byte metrics.

    ``top_ops`` keeps its historical shape (``op/count/errors/avg_ms/total_bytes``)
    and gains additive metrics; ``operations`` carries the same metrics for every
    operation, not just the top N.  Empty history yields zeroed totals and empty
    lists rather than errors.
    """
    if since_hours is not None and since_hours <= 0:
        raise UsageError("--since-hours 必须大于 0")
    events = _read_all_events(cfg)
    cutoff = (time.time() - float(since_hours) * 3600.0) if since_hours is not None else None
    filtered = [
        ev for ev in events
        if cutoff is None or float(ev.get("ts_epoch") or 0.0) >= cutoff
    ]
    by_op: dict[str, dict[str, Any]] = {}
    recent_projects: list[str] = []
    seen_proj: set[str] = set()
    ok_count = 0
    err_count = 0
    mut_count = 0
    total_ms = 0.0
    total_bytes = 0

    for ev in reversed(filtered):
        proj = ev.get("project")
        if proj and str(proj) not in seen_proj and len(recent_projects) < 10:
            seen_proj.add(str(proj))
            recent_projects.append(str(proj))
        op_name = str(ev.get("op") or "unknown")
        ok = bool(ev.get("ok", True))
        dur = float(ev.get("duration_ms") or 0.0)
        ob = int(ev.get("output_bytes") or 0)
        if ok:
            ok_count += 1
        else:
            err_count += 1
        if ev.get("mutating"):
            mut_count += 1
        total_ms += dur
        total_bytes += ob
        slot = by_op.setdefault(
            op_name,
            {
                "op": op_name,
                "count": 0,
                "errors": 0,
                "mutating": 0,
                "durations": [],
                "sizes": [],
            },
        )
        slot["count"] += 1
        if not ok:
            slot["errors"] += 1
        if ev.get("mutating"):
            slot["mutating"] += 1
        slot["durations"].append(dur)
        slot["sizes"].append(float(ob))

    ordered = sorted(by_op.values(), key=lambda x: (-x["count"], x["op"]))
    operations = [_op_metrics(row) for row in ordered]
    top_ops = operations[: max(1, top_n)]

    return {
        "history_file": str(events_path(cfg)),
        "total_events": len(filtered),
        "ok_count": ok_count,
        "error_count": err_count,
        "mutating_count": mut_count,
        "total_duration_ms": round(total_ms, 2),
        "total_output_bytes": total_bytes,
        "recent_projects": recent_projects,
        "top_ops": top_ops,
        "operations": operations,
    }


def _brief_event(ev: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not ev:
        return None
    brief: dict[str, Any] = {
        "event_id": ev.get("event_id"),
        "ts": ev.get("ts"),
        "op": ev.get("op"),
        "ok": ev.get("ok"),
    }
    if ev.get("project"):
        brief["project"] = ev["project"]
    if ev.get("effect_tier"):
        brief["effect_tier"] = ev["effect_tier"]
    if ev.get("error"):
        err = str(ev["error"])
        brief["error"] = err if len(err) <= 100 else err[:97] + "..."
    return brief


def recent_system_memory(cfg: RuntimeConfig) -> dict[str, Any]:
    """Return a minimal cross-session summary of recent CLI mutations and errors."""
    events = _read_all_events(cfg)
    if not events:
        return {"events_total": 0}
    last_mut = next((e for e in reversed(events) if e.get("mutating")), None)
    last_err = next((e for e in reversed(events) if not e.get("ok", True)), None)
    out: dict[str, Any] = {
        "events_total": len(events),
        "last_op": _brief_event(events[-1]),
    }
    if last_mut:
        out["last_mutation"] = _brief_event(last_mut)
    if last_err:
        out["last_error"] = _brief_event(last_err)
    return out


def clear_events(cfg: RuntimeConfig, *, keep_last: int = 0, apply: bool = False) -> dict[str, Any]:
    if keep_last < 0:
        raise UsageError("--keep-last 不能为负数")
    path = events_path(cfg)
    arch = _archive_path(cfg)
    events = _read_all_events(cfg)
    before = len(events)
    kept = events[-keep_last:] if keep_last > 0 else []
    removed = before - len(kept)

    def _line(event: Any) -> str:
        return json.dumps(event, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"

    # Same arithmetic for preview and --apply: file size minus the bytes that
    # will be kept. This also covers BOM/blank-line differences that a naive
    # per-event sum would miss.
    kept_bytes = sum(len(_line(event).encode("utf-8")) for event in kept)
    file_bytes = path.stat().st_size if path.exists() else 0
    removed_bytes = max(0, file_bytes - kept_bytes)

    if apply:
        with _WRITE_LOCK:
            if arch.exists():
                arch.unlink()
            if kept:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".jsonl.tmp")
                tmp.write_text("".join(_line(event) for event in kept), encoding="utf-8")
                tmp.replace(path)
            elif path.exists():
                path.unlink()

    return {
        "history_file": str(path),
        "before_count": before,
        "after_count": len(kept),
        "removed_count": removed,
        "removed_bytes": removed_bytes,
        "applied": bool(apply),
        "effect_tier": "applied_to_disk" if apply else "previewed",
        "persisted_to_disk": bool(apply),
    }
