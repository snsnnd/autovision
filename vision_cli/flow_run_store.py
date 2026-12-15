"""Durable storage for ``flow run`` progress and resumable paused runs.

Each run lives in ``<state_dir>/flow_runs/<run_id>.json``.  A run id is
restricted to a single safe path segment (``uuid.uuid4().hex`` is recommended),
writes are atomic (temp file + :func:`os.replace`), and an existing corrupt
record is *never* silently overwritten or deleted: readers receive a structured
error instead.  The record only describes local harness state; it is not proof
that any host write happened.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import RuntimeConfig
from .errors import UsageError, ValidationError

SCHEMA_VERSION = 1
RUNS_DIR_NAME = "flow_runs"

STATUS_RUNNING = "running"
STATUS_PAUSED = "paused"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

STATUSES = frozenset({
    STATUS_RUNNING,
    STATUS_PAUSED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_CANCELLED,
})
TERMINAL_STATUSES = frozenset({STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED})

# A run id becomes a file name, so allow only one safe path segment.
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


class FlowRunStoreError(ValidationError):
    """The run record exists but cannot be parsed or violates the schema."""


def runs_dir(cfg: RuntimeConfig) -> Path:
    return Path(cfg.state_dir) / RUNS_DIR_NAME


def normalize_run_id(raw: Any) -> str:
    """Return a safe run id segment or raise :class:`UsageError`."""
    run_id = str(raw if raw is not None else "").strip()
    if not run_id or not _RUN_ID_RE.fullmatch(run_id):
        raise UsageError(
            f"非法 flow run_id {raw!r}（仅允许字母/数字/下划线/连字符的单段名称）"
        )
    return run_id


def new_run_id() -> str:
    return uuid.uuid4().hex


def run_path(cfg: RuntimeConfig, run_id: str) -> Path:
    return runs_dir(cfg) / f"{normalize_run_id(run_id)}.json"


def cancel_marker_path(cfg: RuntimeConfig, run_id: str) -> Path:
    """Sidecar marker that survives concurrent ``update_run`` lost-update races."""
    return runs_dir(cfg) / f"{normalize_run_id(run_id)}.cancel"


def request_cancel(cfg: RuntimeConfig, run_id: str) -> Path:
    rid = normalize_run_id(run_id)
    path = cancel_marker_path(cfg, rid)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(path, {"run_id": rid, "requested_at": _utc_now()})
    return path


def is_cancel_requested(cfg: RuntimeConfig, run_id: str) -> bool:
    try:
        return cancel_marker_path(cfg, run_id).is_file()
    except UsageError:
        return False


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _file_time_iso(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(
            timespec="milliseconds"
        )
    except OSError:
        return ""


_WIN_SHARING_VIOLATION = {5, 32, 33}


def _replace_with_retry(tmp: Path, path: Path, *, attempts: int = 40) -> None:
    """``os.replace`` with a short retry window for Windows sharing violations.

    A concurrent reader (for example ``flow cancel`` polling a running flow) can
    hold the destination open long enough that Windows refuses the replace with
    ``PermissionError``/WinError 5/32/33. POSIX replaces are atomic and never hit
    this path in practice.
    """
    delay = 0.005
    for attempt in range(max(1, attempts)):
        try:
            os.replace(tmp, path)
            return
        except (PermissionError, OSError) as exc:
            winerror = getattr(exc, "winerror", None)
            transient = isinstance(exc, PermissionError) or winerror in _WIN_SHARING_VIOLATION
            if not transient or attempt + 1 >= attempts:
                raise
            time.sleep(delay)
            delay = min(0.1, delay * 2)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write ``payload`` to ``path`` through a same-directory temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def empty_run_record(
    *,
    run_id: str,
    source: str = "",
    vars_map: dict[str, Any] | None = None,
    spec: dict[str, Any] | None = None,
    step_ids: Iterable[str] | None = None,
    plan_summary: dict[str, Any] | None = None,
    trace_id: str | None = None,
    status: str = STATUS_RUNNING,
    next_step: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Build a fresh JSON-safe run record."""
    rid = normalize_run_id(run_id)
    ids = [str(s) for s in (step_ids or ())]
    stamp = now or _utc_now()
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": rid,
        "status": status,
        "source": str(source or ""),
        "vars": dict(vars_map or {}),
        "spec": spec,
        "step_ids": ids,
        "step_results": {},
        "result_rows": {},
        "completed_steps": [],
        "next_step": next_step if next_step is not None else (ids[0] if ids else None),
        "pause_reason": None,
        "created_at": stamp,
        "updated_at": stamp,
        "plan_summary": plan_summary,
        "plan_error": None,
        "finally_executed": False,
        "on_error_executed": False,
        "on_error_results": [],
        "finally_results": [],
        "first_fail": None,
        "trace_id": trace_id,
        "mutating_count": 0,
        "projects": [],
        "returncode": None,
        "error": None,
    }


def _load_record(path: Path, *, expected_run_id: str | None = None) -> dict[str, Any]:
    """Parse one record; never repair, replace, or delete it on failure."""
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise FlowRunStoreError(f"读取 flow run 记录失败 ({path}): {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise FlowRunStoreError(f"flow run 记录损坏（不是合法 JSON）且已保留原文件: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise FlowRunStoreError(f"flow run 记录损坏（必须是 JSON 对象）且已保留原文件: {path}")
    stored_id = str(data.get("run_id") or "")
    if not stored_id:
        raise FlowRunStoreError(f"flow run 记录损坏（缺少 run_id）且已保留原文件: {path}")
    if expected_run_id is not None and stored_id != expected_run_id:
        raise FlowRunStoreError(
            f"flow run 记录 run_id 不匹配（文件={path.stem!r}, 内容={stored_id!r}），已保留原文件: {path}"
        )
    if data.get("schema_version") != SCHEMA_VERSION:
        raise FlowRunStoreError(
            f"flow run 记录 schema_version 不支持（期望 {SCHEMA_VERSION}，实际 {data.get('schema_version')!r}）: {path}"
        )
    if data.get("status") not in STATUSES:
        raise FlowRunStoreError(f"flow run 记录 status 非法: {data.get('status')!r} ({path})")
    return data


def create_run(
    cfg: RuntimeConfig,
    *,
    run_id: str | None = None,
    source: str = "",
    vars_map: dict[str, Any] | None = None,
    spec: dict[str, Any] | None = None,
    step_ids: Iterable[str] | None = None,
    plan_summary: dict[str, Any] | None = None,
    trace_id: str | None = None,
    status: str = STATUS_RUNNING,
    next_step: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Create a new run record atomically; an existing id is never overwritten."""
    if status not in STATUSES:
        raise UsageError(f"非法 flow run 状态: {status!r}")
    rid = normalize_run_id(run_id) if run_id is not None else new_run_id()
    path = run_path(cfg, rid)
    if path.exists():
        raise FlowRunStoreError(f"flow run 记录已存在，拒绝覆盖: {path}")
    # A fresh run must not inherit a cancel request left by an earlier run id.
    cancel_marker_path(cfg, rid).unlink(missing_ok=True)
    record = empty_run_record(
        run_id=rid,
        source=source,
        vars_map=vars_map,
        spec=spec,
        step_ids=step_ids,
        plan_summary=plan_summary,
        trace_id=trace_id,
        status=status,
        next_step=next_step,
        now=now,
    )
    _atomic_write_json(path, record)
    return record


def read_run(cfg: RuntimeConfig, run_id: str) -> dict[str, Any]:
    """Read one run record. Missing -> UsageError; corrupt -> FlowRunStoreError."""
    rid = normalize_run_id(run_id)
    path = run_path(cfg, rid)
    if not path.is_file():
        raise UsageError(f"未找到 flow run 记录: {rid} ({path})")
    return _load_record(path, expected_run_id=rid)


def update_run(
    cfg: RuntimeConfig,
    run_id: str,
    *,
    now: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Merge fields into an existing record and atomically replace it.

    ``run_id``/``schema_version`` cannot be rewritten.  A record that has already
    been marked ``cancelled`` stays cancelled even if an in-flight executor later
    reports ``running``/``completed``; other progress fields are still updated.
    """
    rid = normalize_run_id(run_id)
    path = run_path(cfg, rid)
    if not path.is_file():
        raise UsageError(f"未找到 flow run 记录: {rid} ({path})")
    record = _load_record(path, expected_run_id=rid)
    if "run_id" in fields and str(fields["run_id"]) != rid:
        raise UsageError("flow run 记录的 run_id 不可修改")
    if "schema_version" in fields and fields["schema_version"] != SCHEMA_VERSION:
        raise UsageError("flow run 记录的 schema_version 不可修改")
    previous_status = record.get("status")
    for key, value in fields.items():
        if key in ("run_id", "schema_version"):
            continue
        record[key] = value
    if previous_status == STATUS_CANCELLED:
        record["status"] = STATUS_CANCELLED
    elif previous_status not in (STATUS_COMPLETED, STATUS_FAILED) and is_cancel_requested(cfg, rid):
        # The executor may have read a "running" snapshot before ``flow cancel``
        # wrote the record; the sidecar marker makes cancellation win anyway.
        record["status"] = STATUS_CANCELLED
    record["updated_at"] = now or _utc_now()
    record["schema_version"] = SCHEMA_VERSION
    _atomic_write_json(path, record)
    return record


def _summary(record: dict[str, Any], path: Path) -> dict[str, Any]:
    step_ids = record.get("step_ids") or []
    completed = record.get("completed_steps") or []
    return {
        "run_id": record.get("run_id"),
        "status": record.get("status"),
        "source": record.get("source"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "steps_total": len(step_ids) if isinstance(step_ids, list) else 0,
        "steps_completed": len(completed) if isinstance(completed, list) else 0,
        "completed_steps": list(completed) if isinstance(completed, list) else [],
        "next_step": record.get("next_step"),
        "pause_reason": record.get("pause_reason"),
        "path": str(path),
    }


def _timestamp_key(value: Any) -> float:
    """Normalize ISO-8601/epoch timestamps for deterministic newest-first order."""
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            return float(raw)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def list_run_summaries(cfg: RuntimeConfig, *, limit: int = 20) -> list[dict[str, Any]]:
    """Return recent run summaries, newest ``updated_at`` first.

    Corrupt records are reported as ``status: "corrupt"`` entries rather than
    being skipped or repaired.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise UsageError("limit 必须是正整数")
    directory = runs_dir(cfg)
    rows: list[dict[str, Any]] = []
    if directory.is_dir():
        for path in directory.iterdir():
            if not path.is_file() or path.suffix.lower() != ".json":
                continue
            try:
                record = _load_record(path, expected_run_id=path.stem)
            except FlowRunStoreError as exc:
                rows.append({
                    "run_id": path.stem,
                    "status": "corrupt",
                    "corrupt": True,
                    "error": str(exc),
                    "updated_at": _file_time_iso(path),
                    "path": str(path),
                })
                continue
            rows.append(_summary(record, path))
    rows.sort(
        key=lambda row: (_timestamp_key(row.get("updated_at")), str(row.get("run_id") or "")),
        reverse=True,
    )
    return rows[:limit]
