"""Durable, conflict-aware storage for online-to-XML persist plans.

Plans record attribute values that were applied to a running host but not yet
written into the project XML.  They are shared by concurrent CLI processes
(``attr set --persist``) and applied by ``host stop``, so every read-modify-
write cycle is protected by a thread lock plus a cross-process file lock and
committed with an atomic replace.

Failure rules (docs/native-kernel-refactor.md Phase 9):
  * a corrupt plan is never silently replaced; callers get a structured error;
  * a missing project XML keeps the plan pending instead of discarding it;
  * only pairs that were actually committed are removed from the plan;
  * conflicting concurrent writes keep both values visible (existing value in
    ``pairs``, incoming value in ``conflicts``) until resolved.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from .errors import ValidationError

SCHEMA_VERSION = 2
_LEGACY_VERSION = 1
_MAX_CONFLICTS = 200
_MAX_HISTORY = 20

_PLAN_LOCKS_GUARD = threading.Lock()
_PLAN_LOCKS: dict[Path, threading.RLock] = {}


def _lock_for(path: Path) -> threading.RLock:
    resolved = path.resolve()
    with _PLAN_LOCKS_GUARD:
        lock = _PLAN_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _PLAN_LOCKS[resolved] = lock
        return lock


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _sha256_pairs(pairs: Mapping[str, Any]) -> str:
    canonical = json.dumps({str(k): str(v) for k, v in pairs.items()}, ensure_ascii=False,
                           sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _safe_key(project: str) -> str:
    stem = Path(str(project)).stem.strip()
    return "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in stem).strip("_") or "default"


def plan_dir(cfg: Any) -> Path:
    return Path(cfg.state_dir) / "persist_plans"


def plan_path(cfg: Any, project: str) -> Path:
    return plan_dir(cfg) / f"{_safe_key(project)}.json"


class CorruptPersistPlan(ValidationError):
    """Raised when an existing plan cannot be parsed; it is never overwritten."""


@contextmanager
def _file_lock(path: Path, *, timeout: float = 5.0) -> Iterator[None]:
    """Cross-process exclusive lock using only the standard library."""
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    deadline = time.monotonic() + max(0.1, timeout)
    try:
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise ValidationError(f"持久化计划锁超时: {lock_path}")
                    time.sleep(0.05)
            try:
                yield
            finally:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise ValidationError(f"持久化计划锁超时: {lock_path}")
                    time.sleep(0.05)
            try:
                yield
            finally:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        handle.close()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp")
    raw = json.dumps(dict(payload), ensure_ascii=False, indent=2)
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(raw)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _empty_plan(project: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "version": _LEGACY_VERSION,
        "project": Path(str(project)).stem,
        "updated_at": _utc_now(),
        "previous_pairs_hash": None,
        "pairs": {},
        "conflicts": {},
        "last_apply": None,
    }


def _parse_plan(raw_text: str, project: str) -> dict[str, Any]:
    try:
        loaded = json.loads(raw_text)
    except ValueError as exc:
        raise CorruptPersistPlan(
            f"持久化计划不是合法 JSON，已保留原文件以避免丢失待固化参数: {exc}"
        ) from exc
    if not isinstance(loaded, dict):
        raise CorruptPersistPlan("持久化计划必须是 JSON 对象，已保留原文件")
    pairs = loaded.get("pairs")
    if not isinstance(pairs, dict):
        raise CorruptPersistPlan("持久化计划缺少 pairs 对象，已保留原文件")
    plan = _empty_plan(project)
    if loaded.get("project"):
        plan["project"] = str(loaded["project"])
    plan["pairs"] = {str(k): str(v) for k, v in pairs.items() if str(k)}
    try:
        plan["version"] = max(_LEGACY_VERSION, int(loaded.get("version") or _LEGACY_VERSION))
    except (TypeError, ValueError):
        plan["version"] = _LEGACY_VERSION
    plan["updated_at"] = str(loaded.get("updated_at") or plan["updated_at"])
    plan["previous_pairs_hash"] = loaded.get("previous_pairs_hash")
    conflicts = loaded.get("conflicts")
    plan["conflicts"] = conflicts if isinstance(conflicts, dict) else {}
    history = loaded.get("history")
    plan["history"] = history[-_MAX_HISTORY:] if isinstance(history, list) else []
    last_apply = loaded.get("last_apply")
    plan["last_apply"] = last_apply if isinstance(last_apply, dict) else None
    return plan


def load_plan(cfg: Any, project: str) -> dict[str, Any] | None:
    """Return the parsed plan or ``None`` when no plan file exists.

    Raises :class:`CorruptPersistPlan` for malformed files instead of treating
    them as empty, so callers cannot accidentally overwrite pending writes.
    """
    path = plan_path(cfg, project)
    if not path.is_file():
        return None
    return _parse_plan(path.read_text(encoding="utf-8-sig"), project)


def _incoming_pairs(writes: list[dict[str, Any]]) -> dict[str, str]:
    incoming: dict[str, str] = {}
    for row in writes or []:
        attr = str(row.get("attribute") or "").strip()
        value = row.get("readback") if row.get("readback") is not None else row.get("requested")
        if attr and value is not None:
            incoming[attr] = str(value)
    return incoming


def queue_writes(cfg: Any, project: str, writes: list[dict[str, Any]]) -> Path:
    """Merge ``writes`` into the project's plan atomically and return its path."""
    path = plan_path(cfg, project)
    incoming = _incoming_pairs(writes)
    with _lock_for(path):
        with _file_lock(path):
            if path.is_file():
                plan = _parse_plan(path.read_text(encoding="utf-8-sig"), project)
            else:
                plan = _empty_plan(project)
            previous_pairs = dict(plan["pairs"])
            conflicts = dict(plan.get("conflicts") or {})
            now = _utc_now()
            for attr, value in incoming.items():
                if attr in plan["pairs"]:
                    existing = str(plan["pairs"][attr])
                    if existing == value:
                        # Idempotent re-queue: keep the plan, clear a stale conflict.
                        if _conflict_matches(conflicts.get(attr), value):
                            conflicts.pop(attr, None)
                        continue
                    conflicts[attr] = {
                        "existing": existing,
                        "incoming": value,
                        "detected_at": now,
                    }
                    continue
                plan["pairs"][attr] = value
                existing_conflict = conflicts.get(attr)
                if _conflict_matches(existing_conflict, value):
                    conflicts.pop(attr, None)
            if len(conflicts) > _MAX_CONFLICTS:
                for key in list(conflicts.keys())[: len(conflicts) - _MAX_CONFLICTS]:
                    conflicts.pop(key, None)
            history = list(plan.get("history") or [])
            if incoming:
                history.append({
                    "at": now,
                    "queued": sorted(incoming),
                    "conflicted": sorted(k for k in incoming if k in conflicts),
                    "previous_pairs_hash": _sha256_pairs(previous_pairs),
                })
            plan.update({
                "schema_version": SCHEMA_VERSION,
                "version": int(plan.get("version") or _LEGACY_VERSION) + 1,
                "project": Path(str(project)).stem,
                "updated_at": now,
                "previous_pairs_hash": _sha256_pairs(previous_pairs) if previous_pairs else None,
                "pairs": plan["pairs"],
                "conflicts": conflicts,
                "history": history[-_MAX_HISTORY:],
            })
            _atomic_write_json(path, plan)
    return path


def _conflict_matches(conflict: Any, incoming: str) -> bool:
    return isinstance(conflict, dict) and str(conflict.get("incoming")) == str(incoming)


def resolve_conflict(cfg: Any, project: str, attribute: str, *, take: str = "incoming") -> dict[str, Any]:
    """Resolve one queued conflict by keeping either the incoming or existing value."""
    if take not in ("incoming", "existing"):
        raise ValidationError("take 必须为 incoming 或 existing")
    path = plan_path(cfg, project)
    with _lock_for(path):
        with _file_lock(path):
            if not path.is_file():
                raise ValidationError(f"持久化计划不存在: {path}")
            plan = _parse_plan(path.read_text(encoding="utf-8-sig"), project)
            conflicts = dict(plan.get("conflicts") or {})
            conflict = conflicts.get(attribute)
            if not isinstance(conflict, dict):
                raise ValidationError(f"待固化计划中无该冲突: {attribute}")
            previous_pairs = dict(plan["pairs"])
            if take == "incoming":
                plan["pairs"][attribute] = str(conflict.get("incoming"))
            conflicts.pop(attribute, None)
            plan.update({
                "schema_version": SCHEMA_VERSION,
                "version": int(plan.get("version") or _LEGACY_VERSION) + 1,
                "updated_at": _utc_now(),
                "previous_pairs_hash": _sha256_pairs(previous_pairs) if previous_pairs else None,
                "conflicts": conflicts,
            })
            _atomic_write_json(path, plan)
            return {"attribute": attribute, "value": plan["pairs"].get(attribute), "remaining_conflicts": len(conflicts)}


def _write_remaining(path: Path, plan: dict[str, Any], *, remaining: dict[str, str],
                     skipped: dict[str, str], applied: dict[str, str]) -> str:
    """Persist unresolved entries, or delete the plan when nothing is pending."""
    conflicts = dict(plan.get("conflicts") or {})
    if not remaining and not conflicts:
        path.unlink(missing_ok=True)
        return "deleted"
    previous_pairs = dict(plan["pairs"])
    plan.update({
        "schema_version": SCHEMA_VERSION,
        "version": int(plan.get("version") or _LEGACY_VERSION) + 1,
        "updated_at": _utc_now(),
        "previous_pairs_hash": _sha256_pairs(previous_pairs) if previous_pairs else None,
        "pairs": remaining,
        "conflicts": conflicts,
        "last_apply": {
            "at": _utc_now(),
            "applied": sorted(applied),
            "pending": sorted(remaining),
            "skipped": dict(skipped),
        },
    })
    _atomic_write_json(path, plan)
    return "kept_pending"


def apply_plan(cfg: Any, project: str, *, document_factory: Any = None) -> dict[str, Any] | None:
    """Apply pending pairs to the project XML, retaining anything not committed."""
    from . import xml_store as xs  # local import keeps CLI startup light
    from .errors import UsageError

    path = plan_path(cfg, project)
    if not path.is_file():
        return None

    with _lock_for(path):
        with _file_lock(path):
            try:
                plan = _parse_plan(path.read_text(encoding="utf-8-sig"), project)
            except CorruptPersistPlan as exc:
                return {
                    "applied": False,
                    "corrupt": True,
                    "project": Path(str(project)).stem,
                    "plan": str(path),
                    "error": str(exc),
                }
            pairs = dict(plan["pairs"])
            conflicts = dict(plan.get("conflicts") or {})
            if not pairs:
                if conflicts:
                    return {
                        "applied": False,
                        "project": Path(str(project)).stem,
                        "plan": str(path),
                        "pairs": {},
                        "skipped": {},
                        "conflicts": conflicts,
                    }
                path.unlink(missing_ok=True)
                return None

            proj_file = cfg.resolve_project_file(Path(str(project)).stem)
            if not proj_file.is_file():
                return {
                    "applied": False,
                    "project": proj_file.stem,
                    "pairs": {},
                    "skipped": {k: "project_xml_missing" for k in pairs},
                    "pending_remaining": sorted(pairs),
                    "plan": str(path),
                }

            doc = (document_factory or xs.ProjectDocument.open)(proj_file)
            applied_pairs: dict[str, str] = {}
            skipped_pairs: dict[str, str] = {}
            for full_key, val in pairs.items():
                if "." not in full_key:
                    skipped_pairs[str(full_key)] = "invalid_key_format"
                    continue
                parts = full_key.split(".")
                try:
                    if len(parts) == 2:
                        doc.set_component_prop(parts[0], parts[1], str(val))
                    else:
                        doc.set_component_prop(parts[0], ".".join(parts[2:]), str(val), slot_name=parts[1])
                    applied_pairs[str(full_key)] = str(val)
                except (UsageError, ValidationError) as exc:
                    skipped_pairs[str(full_key)] = f"runtime_dynamic_or_missing_in_xml: {exc}"
            outcome = None
            if applied_pairs:
                outcome = doc.commit(apply=True, backup_root=cfg.backup_dir, strict=True)

            remaining = {k: v for k, v in pairs.items() if k not in applied_pairs}
            state = _write_remaining(path, plan, remaining=remaining,
                                     skipped=skipped_pairs, applied=applied_pairs)
            res: dict[str, Any] = {
                "applied": bool(applied_pairs),
                "project": proj_file.stem,
                "pairs": applied_pairs,
                "skipped": skipped_pairs,
                "pending_remaining": sorted(remaining),
                "plan_state": state,
            }
            if remaining or conflicts:
                res["plan"] = str(path)
            if conflicts:
                res["conflicts"] = conflicts
            if outcome is not None:
                res["commit"] = outcome
            return res


def plan_snapshot(cfg: Any, project: str) -> dict[str, Any]:
    """Read-only summary for diagnostics/status commands."""
    path = plan_path(cfg, project)
    if not path.is_file():
        return {"exists": False, "path": str(path), "pairs": 0, "conflicts": 0}
    try:
        plan = load_plan(cfg, project) or {}
    except CorruptPersistPlan as exc:
        return {"exists": True, "path": str(path), "corrupt": True, "error": str(exc)}
    return {
        "exists": True,
        "path": str(path),
        "project": plan.get("project"),
        "version": plan.get("version"),
        "updated_at": plan.get("updated_at"),
        "pairs": len(plan.get("pairs") or {}),
        "conflicts": len(plan.get("conflicts") or {}),
        "pending_keys": sorted((plan.get("pairs") or {}).keys()),
        "conflict_keys": sorted((plan.get("conflicts") or {}).keys()),
    }
