"""Durable experiment studies, trials, lineage and trigger registry.

Layout (all JSON written atomically via a temporary sibling + ``os.replace``)::

    <state_dir>/experiments/
        studies/<study_id>.json
        trials/<study_id>/<trial_id>.json
        triggers/<trigger_id>.json

Design rules:

* IDs are single path components matching ``[A-Za-z0-9][A-Za-z0-9._-]*``;
  separators, ``..``, NUL and absolute paths are rejected before any I/O.
* A record is never overwritten: ``create_*`` refuses an existing id, and
  update/read raise :class:`ValidationError` for corrupt JSON instead of
  replacing it with an empty record.
* Reads are deterministic: listings sort by ``(created_at, id)`` (or
  ``updated_at`` for retention) and tolerates unrelated/corrupt files by
  reporting them under ``skipped``.
* Retention only removes *terminal* studies; ``active`` / ``paused`` studies
  are never deleted.
"""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .errors import ConflictError, UsageError, ValidationError
from .tune_run_store import atomic_write_json

SCHEMA_VERSION = 1
EXPERIMENTS_DIRNAME = "experiments"
STUDIES_DIRNAME = "studies"
TRIALS_DIRNAME = "trials"
TRIGGERS_DIRNAME = "triggers"

STUDY_STATUSES = frozenset({"active", "paused", "completed", "abandoned", "archived"})
TERMINAL_STUDY_STATUSES = frozenset({"completed", "abandoned", "archived"})
TRIAL_STATUSES = frozenset({"planned", "running", "succeeded", "failed", "aborted"})
TRIAL_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "aborted"})
TRIGGER_KINDS = frozenset({"retune_trigger", "dataset_refresh_trigger"})
TRIGGER_STATUSES = frozenset({"recorded", "enqueued", "enqueue_failed"})

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_UNSET = object()

_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[Path, threading.RLock] = {}


def _lock_for(state_dir: str | Path) -> threading.RLock:
    resolved = Path(state_dir).resolve()
    with _LOCKS_GUARD:
        lock = _LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[resolved] = lock
        return lock


# ---------------------------------------------------------------------------
# Paths and IDs
# ---------------------------------------------------------------------------
def experiments_dir(state_dir: str | Path) -> Path:
    return Path(state_dir) / EXPERIMENTS_DIRNAME


def studies_dir(state_dir: str | Path) -> Path:
    return experiments_dir(state_dir) / STUDIES_DIRNAME


def trials_root(state_dir: str | Path) -> Path:
    return experiments_dir(state_dir) / TRIALS_DIRNAME


def trials_dir(state_dir: str | Path, study_id: str) -> Path:
    return trials_root(state_dir) / validate_id(study_id, "study_id")


def triggers_dir(state_dir: str | Path) -> Path:
    return experiments_dir(state_dir) / TRIGGERS_DIRNAME


def validate_id(value: Any, label: str = "id") -> str:
    """Return a path-safe single-component id or raise :class:`UsageError`."""
    text = str(value or "").strip()
    if not text:
        raise UsageError(f"{label} 不能为空")
    if text in (".", "..") or "/" in text or "\\" in text or "\x00" in text:
        raise UsageError(f"非法 {label}: {value!r}")
    if not _ID_PATTERN.match(text):
        raise UsageError(
            f"非法 {label}: {value!r}（仅允许字母/数字开头，且只含 A-Z a-z 0-9 . _ -）"
        )
    return text


def _new_id(prefix: str) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    return f"{prefix}_{stamp}_{uuid.uuid4().hex[:8]}"


def _record_path(base: Path, record_id: str) -> Path:
    path = (base / f"{record_id}.json").resolve()
    if path.parent != base.resolve():
        raise UsageError(f"非法记录路径: {record_id!r}")
    return path


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------
def _read_json_strict(path: Path, label: str) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(f"{label} 不可读: {path}: {exc}") from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ValidationError(f"{label} JSON 解析失败: {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValidationError(f"{label} JSON 不是对象: {path}")
    return payload


def _mapping(value: Any, label: str, *, allow_none: bool = True) -> dict[str, Any]:
    if value is None and allow_none:
        return {}
    if not isinstance(value, Mapping):
        raise UsageError(f"{label} 必须是 JSON 对象")
    return dict(value)


def _fingerprint(value: Any, label: str) -> str | None:
    """Accept an opaque fingerprint string; serialize non-strings deterministically."""
    if value is None:
        return None
    if isinstance(value, str):
        return value if value.strip() else None
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError) as exc:
        raise UsageError(f"{label} 无法序列化为指纹: {exc}") from exc


def _text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise UsageError(f"{label} 必须是字符串")
    return value if value.strip() else None


def _tags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise UsageError("tags 必须是字符串数组")
    out: list[str] = []
    for item in value:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _budget(value: Any) -> dict[str, Any]:
    raw = _mapping(value, "budget")
    out: dict[str, Any] = {}
    aliases = {
        "max_seconds": ("max_seconds", "max_time_s", "max_time_seconds"),
        "max_trials": ("max_trials", "max_trial"),
    }
    for canonical, names in aliases.items():
        selected = next((name for name in names if raw.get(name) is not None), None)
        if selected is None:
            out[canonical] = None
            continue
        number = raw[selected]
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise UsageError(f"budget.{selected} 必须是数值")
        if number < 0:
            raise UsageError(f"budget.{selected} 不能为负数")
        out[canonical] = int(number) if canonical == "max_trials" else float(number)
    recognized = {name for names in aliases.values() for name in names}
    for key, item in raw.items():
        if key not in recognized:
            out[str(key)] = item
    return out


def _study_status(status: Any, *, default: str = "active") -> str:
    text = str(status or default).strip().lower()
    if text not in STUDY_STATUSES:
        raise UsageError(
            f"study status 可选 {'/'.join(sorted(STUDY_STATUSES))}"
        )
    return text


def _trial_status(status: Any, *, default: str = "planned") -> str:
    text = str(status or default).strip().lower()
    if text not in TRIAL_STATUSES:
        raise UsageError(
            f"trial status 可选 {'/'.join(sorted(TRIAL_STATUSES))}"
        )
    return text


def _result_payload(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return dict(value)
    return {"summary": value}


def _artifacts(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [dict(value)]
    if isinstance(value, (list, tuple)):
        out: list[Any] = []
        for item in value:
            out.append(dict(item) if isinstance(item, Mapping) else item)
        return out
    return [value]


# ---------------------------------------------------------------------------
# Studies
# ---------------------------------------------------------------------------
def create_study(
    state_dir: str | Path,
    *,
    name: str,
    task: str | None = None,
    project: str | None = None,
    algorithm: str | None = None,
    dataset_fingerprint: Any = None,
    environment_fingerprint: Any = None,
    code_fingerprint: Any = None,
    budget: Mapping[str, Any] | None = None,
    status: str = "active",
    tags: Any = None,
    notes: str | None = None,
    study_id: str | None = None,
) -> dict[str, Any]:
    """Create one study record and atomically persist it."""
    study_name = _text(name, "name")
    if not study_name:
        raise UsageError("study name 不能为空")
    sid = (
        validate_id(study_id, "study_id")
        if study_id is not None
        else _new_id("study")
    )
    with _lock_for(state_dir):
        base = studies_dir(state_dir)
        base.mkdir(parents=True, exist_ok=True)
        path = _record_path(base, sid)
        if path.exists():
            raise ConflictError(f"study 已存在，拒绝覆盖: {sid}")
        now = _now_iso()
        record = {
            "schema_version": SCHEMA_VERSION,
            "id": sid,
            "name": study_name,
            "task": _text(task, "task"),
            "project": _text(project, "project"),
            "algorithm": _text(algorithm, "algorithm"),
            "dataset_fingerprint": _fingerprint(
                dataset_fingerprint, "dataset_fingerprint"
            ),
            "environment_fingerprint": _fingerprint(
                environment_fingerprint, "environment_fingerprint"
            ),
            "code_fingerprint": _fingerprint(code_fingerprint, "code_fingerprint"),
            "budget": _budget(budget),
            "status": _study_status(status),
            "tags": _tags(tags),
            "notes": _text(notes, "notes"),
            "created_at": now,
            "updated_at": now,
        }
        atomic_write_json(path, record)
        return dict(record)


def read_study(state_dir: str | Path, study_id: str) -> dict[str, Any]:
    sid = validate_id(study_id, "study_id")
    path = _record_path(studies_dir(state_dir), sid)
    if not path.is_file():
        raise UsageError(f"study 不存在: {sid}")
    record = _read_json_strict(path, "study")
    if str(record.get("id") or "") != sid:
        raise ValidationError(
            f"study 记录 id 不一致: 文件名={sid!r} 内容={record.get('id')!r}"
        )
    return record


def update_study(
    state_dir: str | Path,
    study_id: str,
    *,
    name: Any = _UNSET,
    task: Any = _UNSET,
    project: Any = _UNSET,
    algorithm: Any = _UNSET,
    dataset_fingerprint: Any = _UNSET,
    environment_fingerprint: Any = _UNSET,
    code_fingerprint: Any = _UNSET,
    budget: Any = _UNSET,
    status: Any = _UNSET,
    tags: Any = _UNSET,
    notes: Any = _UNSET,
) -> dict[str, Any]:
    """Update mutable study fields; corrupt records are never overwritten."""
    sid = validate_id(study_id, "study_id")
    with _lock_for(state_dir):
        record = read_study(state_dir, sid)
        if name is not _UNSET:
            value = _text(name, "name")
            if not value:
                raise UsageError("study name 不能为空")
            record["name"] = value
        if task is not _UNSET:
            record["task"] = _text(task, "task")
        if project is not _UNSET:
            record["project"] = _text(project, "project")
        if algorithm is not _UNSET:
            record["algorithm"] = _text(algorithm, "algorithm")
        if dataset_fingerprint is not _UNSET:
            record["dataset_fingerprint"] = _fingerprint(
                dataset_fingerprint, "dataset_fingerprint"
            )
        if environment_fingerprint is not _UNSET:
            record["environment_fingerprint"] = _fingerprint(
                environment_fingerprint, "environment_fingerprint"
            )
        if code_fingerprint is not _UNSET:
            record["code_fingerprint"] = _fingerprint(
                code_fingerprint, "code_fingerprint"
            )
        if budget is not _UNSET:
            record["budget"] = _budget(budget)
        if status is not _UNSET:
            record["status"] = _study_status(status)
        if tags is not _UNSET:
            record["tags"] = _tags(tags)
        if notes is not _UNSET:
            record["notes"] = _text(notes, "notes")
        record["updated_at"] = _now_iso()
        atomic_write_json(_record_path(studies_dir(state_dir), sid), record)
        return dict(record)


def list_studies(
    state_dir: str | Path,
    *,
    status: str | None = None,
    project: str | None = None,
    algorithm: str | None = None,
    tag: str | None = None,
    limit: int = 0,
    newest_first: bool = True,
) -> dict[str, Any]:
    """List studies with deterministic ``(created_at, id)`` ordering."""
    try:
        limit_value = int(limit)
    except (TypeError, ValueError) as exc:
        raise UsageError("limit 必须是整数") from exc
    if limit_value < 0:
        raise UsageError("limit 不能为负数")
    status_value = str(status).strip().lower() if status else None
    if status_value is not None and status_value not in STUDY_STATUSES:
        raise UsageError(f"status 可选 {'/'.join(sorted(STUDY_STATUSES))}")

    base = studies_dir(state_dir)
    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if base.is_dir():
        for path in sorted(base.glob("*.json"), key=lambda p: (p.name.lower(), p.name)):
            try:
                record = _read_json_strict(path, "study")
            except ValidationError as exc:
                skipped.append({"id": path.stem, "error": str(exc)})
                continue
            if str(record.get("id") or path.stem) != path.stem:
                skipped.append(
                    {
                        "id": path.stem,
                        "error": f"id 不一致: {record.get('id')!r}",
                    }
                )
                continue
            if status_value is not None and str(record.get("status")) != status_value:
                continue
            if project is not None and str(record.get("project") or "") != str(project):
                continue
            if algorithm is not None and str(record.get("algorithm") or "") != str(algorithm):
                continue
            if tag is not None and str(tag) not in (record.get("tags") or []):
                continue
            rows.append(record)
    rows.sort(key=lambda row: (str(row.get("created_at") or ""), str(row.get("id") or "")))
    total = len(rows)
    if newest_first:
        rows.reverse()
    if limit_value > 0:
        rows = rows[:limit_value]
    return {
        "studies_dir": str(base),
        "count": len(rows),
        "total": total,
        "limit": limit_value,
        "studies": rows,
        "skipped": skipped,
    }


# ---------------------------------------------------------------------------
# Trials
# ---------------------------------------------------------------------------
def add_trial(
    state_dir: str | Path,
    study_id: str,
    *,
    run_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    objective: Mapping[str, Any] | None = None,
    status: str = "planned",
    result: Any = None,
    parent_id: str | None = None,
    derived_from: str | None = None,
    artifacts: Any = None,
    trial_id: str | None = None,
    allow_terminal_study: bool = False,
) -> dict[str, Any]:
    """Add one trial to an existing study; terminal studies are read-only by default."""
    sid = validate_id(study_id, "study_id")
    tid = (
        validate_id(trial_id, "trial_id")
        if trial_id is not None
        else _new_id("trial")
    )
    parent = validate_id(parent_id, "parent_id") if parent_id else None
    derived = validate_id(derived_from, "derived_from") if derived_from else None
    with _lock_for(state_dir):
        study = read_study(state_dir, sid)
        if (
            str(study.get("status")) in TERMINAL_STUDY_STATUSES
            and not allow_terminal_study
        ):
            raise ValidationError(
                f"study 已处于终态({study.get('status')})，拒绝新增 trial: {sid}"
            )
        base = trials_dir(state_dir, sid)
        base.mkdir(parents=True, exist_ok=True)
        path = _record_path(base, tid)
        if path.exists():
            raise ConflictError(f"trial 已存在，拒绝覆盖: {tid}")
        now = _now_iso()
        record = {
            "schema_version": SCHEMA_VERSION,
            "id": tid,
            "study_id": sid,
            "run_id": _text(run_id, "run_id"),
            "params": _mapping(params, "params"),
            "objective": _mapping(objective, "objective"),
            "status": _trial_status(status),
            "result": _result_payload(result),
            "parent_id": parent,
            "derived_from": derived,
            "artifacts": _artifacts(artifacts),
            "created_at": now,
            "updated_at": now,
            "started_at": now if _trial_status(status) == "running" else None,
            "finished_at": now if _trial_status(status) in TRIAL_TERMINAL_STATUSES else None,
        }
        atomic_write_json(path, record)
        return dict(record)


def read_trial(state_dir: str | Path, study_id: str, trial_id: str) -> dict[str, Any]:
    sid = validate_id(study_id, "study_id")
    tid = validate_id(trial_id, "trial_id")
    path = _record_path(trials_dir(state_dir, sid), tid)
    if not path.is_file():
        raise UsageError(f"trial 不存在: {tid} (study {sid})")
    record = _read_json_strict(path, "trial")
    if str(record.get("id") or "") != tid:
        raise ValidationError(
            f"trial 记录 id 不一致: 文件名={tid!r} 内容={record.get('id')!r}"
        )
    if str(record.get("study_id") or "") != sid:
        raise ValidationError(
            f"trial 记录 study_id 不一致: 期望={sid!r} 内容={record.get('study_id')!r}"
        )
    return record


def update_trial(
    state_dir: str | Path,
    study_id: str,
    trial_id: str,
    *,
    run_id: Any = _UNSET,
    params: Any = _UNSET,
    objective: Any = _UNSET,
    status: Any = _UNSET,
    result: Any = _UNSET,
    parent_id: Any = _UNSET,
    derived_from: Any = _UNSET,
    artifacts: Any = _UNSET,
) -> dict[str, Any]:
    """Update mutable trial fields (status timestamps are maintained automatically)."""
    sid = validate_id(study_id, "study_id")
    tid = validate_id(trial_id, "trial_id")
    with _lock_for(state_dir):
        record = read_trial(state_dir, sid, tid)
        if run_id is not _UNSET:
            record["run_id"] = _text(run_id, "run_id")
        if params is not _UNSET:
            record["params"] = _mapping(params, "params")
        if objective is not _UNSET:
            record["objective"] = _mapping(objective, "objective")
        if result is not _UNSET:
            record["result"] = _result_payload(result)
        if parent_id is not _UNSET:
            record["parent_id"] = (
                validate_id(parent_id, "parent_id") if parent_id else None
            )
        if derived_from is not _UNSET:
            record["derived_from"] = (
                validate_id(derived_from, "derived_from") if derived_from else None
            )
        if artifacts is not _UNSET:
            record["artifacts"] = _artifacts(artifacts)
        now = _now_iso()
        if status is not _UNSET:
            previous = str(record.get("status") or "")
            new_status = _trial_status(status)
            record["status"] = new_status
            if new_status == "running" and previous != "running":
                record["started_at"] = record.get("started_at") or now
            if new_status in TRIAL_TERMINAL_STATUSES:
                record["finished_at"] = now
                record["started_at"] = record.get("started_at") or now
        record["updated_at"] = now
        atomic_write_json(
            _record_path(trials_dir(state_dir, sid), tid), record
        )
        return dict(record)


def list_trials(
    state_dir: str | Path,
    study_id: str,
    *,
    status: str | None = None,
    limit: int = 0,
    newest_first: bool = False,
) -> dict[str, Any]:
    """List trials for one study in deterministic ``(created_at, id)`` order."""
    sid = validate_id(study_id, "study_id")
    try:
        limit_value = int(limit)
    except (TypeError, ValueError) as exc:
        raise UsageError("limit 必须是整数") from exc
    if limit_value < 0:
        raise UsageError("limit 不能为负数")
    status_value = str(status).strip().lower() if status else None
    if status_value is not None and status_value not in TRIAL_STATUSES:
        raise UsageError(f"status 可选 {'/'.join(sorted(TRIAL_STATUSES))}")

    base = trials_dir(state_dir, sid)
    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if base.is_dir():
        for path in sorted(base.glob("*.json"), key=lambda p: (p.name.lower(), p.name)):
            try:
                record = _read_json_strict(path, "trial")
            except ValidationError as exc:
                skipped.append({"id": path.stem, "error": str(exc)})
                continue
            if str(record.get("id") or path.stem) != path.stem:
                skipped.append({"id": path.stem, "error": "id 不一致"})
                continue
            if str(record.get("study_id") or "") != sid:
                skipped.append({"id": path.stem, "error": "study_id 不一致"})
                continue
            if status_value is not None and str(record.get("status")) != status_value:
                continue
            rows.append(record)
    rows.sort(key=lambda row: (str(row.get("created_at") or ""), str(row.get("id") or "")))
    total = len(rows)
    if newest_first:
        rows.reverse()
    if limit_value > 0:
        rows = rows[:limit_value]
    return {
        "study_id": sid,
        "trials_dir": str(base),
        "count": len(rows),
        "total": total,
        "limit": limit_value,
        "trials": rows,
        "skipped": skipped,
    }


def link_tune_run(
    state_dir: str | Path,
    study_id: str,
    run_id: str,
    *,
    trial_id: str | None = None,
    params: Mapping[str, Any] | None = None,
    objective: Mapping[str, Any] | None = None,
    status: str = "succeeded",
    result: Any = None,
    parent_id: str | None = None,
    derived_from: str | None = None,
    artifacts: Any = None,
) -> dict[str, Any]:
    """Attach an existing ``tune_run_store`` run id to a trial.

    With ``trial_id`` the existing trial is updated; otherwise a new trial is
    created.  The run record itself is never read or copied here.
    """
    if trial_id:
        return update_trial(
            state_dir,
            study_id,
            trial_id,
            run_id=run_id,
            params=params if params is not None else _UNSET,
            objective=objective if objective is not None else _UNSET,
            status=status,
            result=result if result is not None else _UNSET,
            parent_id=parent_id if parent_id is not None else _UNSET,
            derived_from=derived_from if derived_from is not None else _UNSET,
            artifacts=artifacts if artifacts is not None else _UNSET,
        )
    return add_trial(
        state_dir,
        study_id,
        run_id=run_id,
        params=params,
        objective=objective,
        status=status,
        result=result,
        parent_id=parent_id,
        derived_from=derived_from,
        artifacts=artifacts,
    )


def find_trial_by_run(
    state_dir: str | Path,
    run_id: str,
    *,
    study_id: str | None = None,
) -> dict[str, Any] | None:
    """Return the first trial linked to ``run_id`` (deterministic order) or ``None``."""
    text = str(run_id or "").strip()
    if not text:
        raise UsageError("run_id 不能为空")
    study_ids = (
        [validate_id(study_id, "study_id")]
        if study_id
        else [
            str(row.get("id"))
            for row in list_studies(state_dir, limit=0)["studies"]
        ]
    )
    for sid in study_ids:
        for trial in list_trials(state_dir, sid)["trials"]:
            if str(trial.get("run_id") or "") == text:
                return trial
    return None


def lineage_summary(state_dir: str | Path, study_id: str) -> dict[str, Any]:
    """Compute deterministic parent/derived-from lineage facts for a study."""
    sid = validate_id(study_id, "study_id")
    read_study(state_dir, sid)
    trials = list_trials(state_dir, sid)["trials"]
    by_id = {str(row.get("id")): row for row in trials}
    children: dict[str, list[str]] = {tid: [] for tid in by_id}
    dangling: list[dict[str, Any]] = []
    cycles: list[str] = []
    depths: dict[str, int] = {}

    for tid, row in by_id.items():
        parent = row.get("parent_id")
        if parent:
            if str(parent) in by_id:
                children.setdefault(str(parent), []).append(tid)
            else:
                dangling.append({"trial_id": tid, "parent_id": parent})
        # Walk the parent chain; detect cycles without recursion.
        depth = 0
        seen: set[str] = {tid}
        current = parent
        while current:
            current_id = str(current)
            if current_id in seen:
                if tid not in cycles:
                    cycles.append(tid)
                break
            seen.add(current_id)
            if current_id not in by_id:
                break
            depth += 1
            current = by_id[current_id].get("parent_id")
        depths[tid] = depth

    for parent, ids in children.items():
        ids.sort(key=lambda i: (str(by_id[i].get("created_at") or ""), i))
    cycles.sort()
    dangling.sort(key=lambda row: (row["trial_id"], str(row["parent_id"])))

    status_counts: dict[str, int] = {}
    for row in trials:
        key = str(row.get("status") or "unknown")
        status_counts[key] = status_counts.get(key, 0) + 1

    nodes = []
    for tid in sorted(
        by_id, key=lambda i: (str(by_id[i].get("created_at") or ""), i)
    ):
        row = by_id[tid]
        nodes.append(
            {
                "trial_id": tid,
                "status": row.get("status"),
                "run_id": row.get("run_id"),
                "parent_id": row.get("parent_id"),
                "derived_from": row.get("derived_from"),
                "depth": depths.get(tid, 0),
                "children": list(children.get(tid) or []),
            }
        )

    roots = [
        node["trial_id"]
        for node in nodes
        if not node.get("parent_id")
        or str(node.get("parent_id")) not in by_id
    ]
    return {
        "study_id": sid,
        "trial_count": len(trials),
        "root_count": len(roots),
        "max_depth": max(depths.values()) if depths else 0,
        "roots": roots,
        "status_counts": dict(sorted(status_counts.items())),
        "children": {key: list(value) for key, value in sorted(children.items())},
        "nodes": nodes,
        "dangling_parents": dangling,
        "cycles": cycles,
        "derived_from": {
            tid: by_id[tid].get("derived_from")
            for tid in sorted(by_id)
            if by_id[tid].get("derived_from") is not None
        },
    }


# ---------------------------------------------------------------------------
# Production feedback triggers
# ---------------------------------------------------------------------------
def validate_trigger_kind(kind: Any) -> str:
    text = str(kind or "").strip()
    if text not in TRIGGER_KINDS:
        raise UsageError(f"trigger kind 可选 {'/'.join(sorted(TRIGGER_KINDS))}")
    return text


def _scan_triggers(
    state_dir: str | Path,
    *,
    kind: str | None = None,
    project: str | None = None,
    study_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    base = triggers_dir(state_dir)
    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if not base.is_dir():
        return rows, skipped
    for path in sorted(base.glob("*.json"), key=lambda p: (p.name.lower(), p.name)):
        try:
            record = _read_json_strict(path, "trigger")
        except ValidationError as exc:
            skipped.append({"id": path.stem, "error": str(exc)})
            continue
        if str(record.get("id") or path.stem) != path.stem:
            skipped.append({"id": path.stem, "error": "id 不一致"})
            continue
        if kind is not None and str(record.get("kind")) != kind:
            continue
        if project is not None and str(record.get("project") or "") != str(project):
            continue
        if study_id is not None and str(record.get("study_id") or "") != str(study_id):
            continue
        rows.append(record)
    rows.sort(key=lambda row: (str(row.get("created_at") or ""), str(row.get("id") or "")))
    return rows, skipped


def record_trigger(
    state_dir: str | Path,
    *,
    kind: str,
    project: str | None = None,
    study_id: str | None = None,
    summary: Any = None,
    payload: Any = None,
    dedupe_key: str | None = None,
    status: str = "recorded",
    job: Any = None,
    enqueue_result: Any = None,
    trigger_id: str | None = None,
) -> dict[str, Any]:
    """Persist one trigger; a matching ``dedupe_key`` returns the existing row.

    The returned dict carries ``duplicate=True`` when no write happened (the
    marker is not persisted).  Corrupt trigger files are ignored by the dedupe
    scan but never overwritten.
    """
    kind_value = validate_trigger_kind(kind)
    status_value = str(status or "recorded").strip().lower()
    if status_value not in TRIGGER_STATUSES:
        raise UsageError(
            f"trigger status 可选 {'/'.join(sorted(TRIGGER_STATUSES))}"
        )
    sid = validate_id(study_id, "study_id") if study_id else None
    key = str(dedupe_key) if dedupe_key is not None else None
    with _lock_for(state_dir):
        if key is not None:
            existing, _skipped = _scan_triggers(
                state_dir,
                kind=kind_value,
                project=project,
                study_id=sid,
            )
            for row in existing:
                if str(row.get("dedupe_key") or "") == key:
                    marker = dict(row)
                    marker["duplicate"] = True
                    return marker
        tid = (
            validate_id(trigger_id, "trigger_id")
            if trigger_id is not None
            else _new_id("trigger")
        )
        base = triggers_dir(state_dir)
        base.mkdir(parents=True, exist_ok=True)
        path = _record_path(base, tid)
        if path.exists():
            raise ConflictError(f"trigger 已存在，拒绝覆盖: {tid}")
        record = {
            "schema_version": SCHEMA_VERSION,
            "id": tid,
            "kind": kind_value,
            "status": status_value,
            "project": _text(project, "project"),
            "study_id": sid,
            "dedupe_key": key,
            "summary": dict(summary) if isinstance(summary, Mapping) else summary,
            "payload": dict(payload) if isinstance(payload, Mapping) else payload,
            "job": dict(job) if isinstance(job, Mapping) else job,
            "enqueue_result": (
                dict(enqueue_result)
                if isinstance(enqueue_result, Mapping)
                else enqueue_result
            ),
            "created_at": _now_iso(),
        }
        atomic_write_json(path, record)
        return dict(record)


def read_trigger(state_dir: str | Path, trigger_id: str) -> dict[str, Any]:
    tid = validate_id(trigger_id, "trigger_id")
    path = _record_path(triggers_dir(state_dir), tid)
    if not path.is_file():
        raise UsageError(f"trigger 不存在: {tid}")
    record = _read_json_strict(path, "trigger")
    if str(record.get("id") or "") != tid:
        raise ValidationError(
            f"trigger 记录 id 不一致: 文件名={tid!r} 内容={record.get('id')!r}"
        )
    return record


def update_trigger(
    state_dir: str | Path,
    trigger_id: str,
    *,
    status: Any = _UNSET,
    summary: Any = _UNSET,
    job: Any = _UNSET,
    enqueue_result: Any = _UNSET,
) -> dict[str, Any]:
    tid = validate_id(trigger_id, "trigger_id")
    with _lock_for(state_dir):
        record = read_trigger(state_dir, tid)
        if status is not _UNSET:
            value = str(status or "").strip().lower()
            if value not in TRIGGER_STATUSES:
                raise UsageError(
                    f"trigger status 可选 {'/'.join(sorted(TRIGGER_STATUSES))}"
                )
            record["status"] = value
        if summary is not _UNSET:
            record["summary"] = (
                dict(summary) if isinstance(summary, Mapping) else summary
            )
        if job is not _UNSET:
            record["job"] = dict(job) if isinstance(job, Mapping) else job
        if enqueue_result is not _UNSET:
            record["enqueue_result"] = (
                dict(enqueue_result)
                if isinstance(enqueue_result, Mapping)
                else enqueue_result
            )
        atomic_write_json(_record_path(triggers_dir(state_dir), tid), record)
        return dict(record)


def list_triggers(
    state_dir: str | Path,
    *,
    kind: str | None = None,
    project: str | None = None,
    study_id: str | None = None,
    limit: int = 0,
    newest_first: bool = True,
) -> dict[str, Any]:
    kind_value = validate_trigger_kind(kind) if kind else None
    sid = validate_id(study_id, "study_id") if study_id else None
    try:
        limit_value = int(limit)
    except (TypeError, ValueError) as exc:
        raise UsageError("limit 必须是整数") from exc
    if limit_value < 0:
        raise UsageError("limit 不能为负数")
    rows, skipped = _scan_triggers(
        state_dir, kind=kind_value, project=project, study_id=sid
    )
    total = len(rows)
    if newest_first:
        rows.reverse()
    if limit_value > 0:
        rows = rows[:limit_value]
    return {
        "triggers_dir": str(triggers_dir(state_dir)),
        "count": len(rows),
        "total": total,
        "limit": limit_value,
        "triggers": rows,
        "skipped": skipped,
    }


def latest_trigger(
    state_dir: str | Path,
    *,
    kind: str | None = None,
    project: str | None = None,
    study_id: str | None = None,
) -> dict[str, Any] | None:
    rows = list_triggers(
        state_dir,
        kind=kind,
        project=project,
        study_id=study_id,
        limit=1,
        newest_first=True,
    )["triggers"]
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Retention / sweep
# ---------------------------------------------------------------------------
def _parse_epoch(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _now_epoch(now: Any) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        value = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return value.timestamp()
    parsed = _parse_epoch(now)
    if parsed is None:
        raise UsageError("now 必须是 epoch 数值或 ISO 时间字符串")
    return parsed


def sweep_studies(
    state_dir: str | Path,
    *,
    older_than_days: float = 30.0,
    keep: int = 0,
    apply: bool = False,
    now: Any = None,
) -> dict[str, Any]:
    """Preview/remove *terminal* studies older than ``older_than_days``.

    ``active`` and ``paused`` studies are always protected.  ``keep`` protects
    the newest N terminal candidates.  Corrupt study records are never deleted;
    they are reported under ``skipped``.  Default is preview only.
    """
    if older_than_days < 0:
        raise UsageError("older_than_days 不能为负数")
    try:
        keep_value = int(keep)
    except (TypeError, ValueError) as exc:
        raise UsageError("keep 必须是整数") from exc
    if keep_value < 0:
        raise UsageError("keep 不能为负数")
    now_epoch = _now_epoch(now)
    cutoff = now_epoch - float(older_than_days) * 86400.0

    base = studies_dir(state_dir)
    candidates: list[dict[str, Any]] = []
    protected_active: list[str] = []
    skipped: list[dict[str, Any]] = []
    if base.is_dir():
        for path in sorted(base.glob("*.json"), key=lambda p: (p.name.lower(), p.name)):
            try:
                record = _read_json_strict(path, "study")
            except ValidationError as exc:
                skipped.append({"id": path.stem, "error": str(exc)})
                continue
            sid = str(record.get("id") or path.stem)
            if sid != path.stem:
                skipped.append({"id": path.stem, "error": "id 不一致"})
                continue
            try:
                validate_id(sid, "study_id")
            except UsageError as exc:
                skipped.append({"id": sid, "error": str(exc)})
                continue
            if str(record.get("status")) not in TERMINAL_STUDY_STATUSES:
                protected_active.append(sid)
                continue
            updated = _parse_epoch(record.get("updated_at"))
            if updated is None:
                try:
                    updated = path.stat().st_mtime
                except OSError:
                    updated = 0.0
            candidates.append({"id": sid, "updated": updated, "status": record.get("status")})

    candidates.sort(key=lambda row: (row["updated"], row["id"]))
    # Newest first for the keep window.
    newest = sorted(candidates, key=lambda row: (row["updated"], row["id"]), reverse=True)
    protected_keep = {row["id"] for row in newest[:keep_value]}
    removable = [
        row
        for row in candidates
        if row["updated"] <= cutoff and row["id"] not in protected_keep
    ]
    removable.sort(key=lambda row: (row["updated"], row["id"]))

    removed_trials = 0
    if apply:
        for row in removable:
            sid = row["id"]
            study_path = _record_path(base, sid)
            trial_path = trials_dir(state_dir, sid)
            try:
                if trial_path.is_dir():
                    removed_trials += len(list(trial_path.glob("*.json")))
                    shutil.rmtree(trial_path)
                if study_path.is_file():
                    study_path.unlink()
            except OSError as exc:
                skipped.append({"id": sid, "error": f"删除失败: {exc}"})
                continue
            row["removed"] = True

    return {
        "studies_dir": str(base),
        "applied": bool(apply),
        "effect_tier": "applied_to_disk" if apply else "previewed",
        "older_than_days": float(older_than_days),
        "keep": keep_value,
        "cutoff": datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat(
            timespec="seconds"
        ),
        "protected_active": protected_active,
        "protected_keep": sorted(protected_keep),
        "removed_studies": [row["id"] for row in removable],
        "kept_studies": sorted(
            row["id"] for row in candidates if row["id"] not in {r["id"] for r in removable}
        ),
        "removed_trial_count": removed_trials if apply else sum(
            len(list(trials_dir(state_dir, row["id"]).glob("*.json")))
            if trials_dir(state_dir, row["id"]).is_dir()
            else 0
            for row in removable
        ),
        "skipped": skipped,
    }
