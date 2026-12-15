"""Lightweight external-change sentinel for MVPlatform project files.

The sentinel never edits MVPlatform source projects.  It only *reads* the
project XML and its companion script directory, keeps an accepted baseline
under ``<state_dir>/watch/<project>/`` and records an ``external.change``
history event when somebody outside vision_cli changed a watched file.

State layout::

    <state_dir>/watch/<project>/
      baseline/<relative path>          accepted file copies (before snapshot)
      state.json                        fingerprints + last scan/event ids
      events/<UTC stamp>_<id>/
        before/<relative path>          copies that existed before the change
        after/<relative path>           copies observed after the change
        meta.json                       structured event metadata
        diff.patch                      unified text diff (binary noted)

Symlinks are never followed for watched files or companion directories.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import history_store as hs
from . import xml_store
from .config import RuntimeConfig
from .errors import UsageError

SCHEMA_VERSION = 1
DEFAULT_EXTENSIONS: tuple[str, ...] = (".xml", ".c")
DEFAULT_GRACE_SECONDS = 5.0
SOURCE = "external_mvplatform"
EXTERNAL_OP = "external.change"

_SCAN_LOCK = threading.Lock()
_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class WatchTarget:
    """Resolved watched project and its sentinel state locations."""

    project: str
    project_file: Path
    companion_dir: Path
    extensions: tuple[str, ...]
    watch_dir: Path
    baseline_dir: Path
    events_dir: Path
    state_file: Path


# --------------------------------------------------------------------------- #
# Path safety and target resolution
# --------------------------------------------------------------------------- #


def _safe_component(raw: str) -> str:
    """Turn a project stem into a single safe directory component."""
    name = _BAD_NAME_CHARS.sub("_", str(raw or "")).strip().strip(".")
    return name or "project"


def safe_rel(rel: str) -> str:
    """Normalize a watch-relative path and reject absolute/traversal forms."""
    text = str(rel or "").replace("\\", "/")
    if not text:
        raise UsageError("监视相对路径不能为空")
    if _DRIVE_PREFIX.match(text):
        raise UsageError(f"监视相对路径不能包含盘符: {rel!r}")
    pure = PurePosixPath(text)
    if pure.is_absolute() or not pure.parts:
        raise UsageError(f"监视相对路径必须位于哨兵目录内: {rel!r}")
    if any(part == ".." for part in pure.parts):
        raise UsageError(f"监视相对路径不能向上穿越: {rel!r}")
    return pure.as_posix()


def normalize_extensions(raw: str | Iterable[str] | None) -> tuple[str, ...]:
    """Return a de-duplicated, dot-prefixed, lowercase extension tuple."""
    if raw is None:
        return DEFAULT_EXTENSIONS
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for item in items:
        ext = str(item or "").strip().lower()
        if not ext:
            continue
        if not ext.startswith("."):
            ext = "." + ext
        if not re.fullmatch(r"\.[a-z0-9_+-]+", ext):
            raise UsageError(f"非法扩展名: {item!r}")
        if ext not in out:
            out.append(ext)
    if not out:
        raise UsageError("扩展名列表不能为空")
    return tuple(out)


def resolve_watch_target(
    cfg: RuntimeConfig,
    project: str,
    *,
    extensions: str | Iterable[str] | None = None,
) -> WatchTarget:
    """Resolve the project XML and compute (without creating) sentinel paths."""
    project_file = cfg.resolve_project_file(project)
    if not project_file.is_file():
        raise UsageError(f"工程文件不存在: {project_file}")
    if project_file.is_symlink():
        raise UsageError(f"工程文件是符号链接，拒绝监视: {project_file}")
    stem = project_file.stem or "project"
    watch_dir = cfg.state_dir / "watch" / _safe_component(stem)
    return WatchTarget(
        project=stem,
        project_file=project_file,
        companion_dir=project_file.parent / stem,
        extensions=normalize_extensions(extensions),
        watch_dir=watch_dir,
        baseline_dir=watch_dir / "baseline",
        events_dir=watch_dir / "events",
        state_file=watch_dir / "state.json",
    )


# --------------------------------------------------------------------------- #
# Small IO helpers
# --------------------------------------------------------------------------- #


def _read_state(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    raw = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    xml_store.atomic_write_bytes(path, raw.encode("utf-8"))


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def _utc_stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _baseline_path(target: WatchTarget, rel: str) -> Path:
    return target.baseline_dir.joinpath(*safe_rel(rel).split("/"))


def _read_baseline(target: WatchTarget, rel: str) -> bytes | None:
    path = _baseline_path(target, rel)
    try:
        if path.is_file() and not path.is_symlink():
            return path.read_bytes()
    except OSError:
        return None
    return None


def _prune_empty_dirs(root: Path) -> None:
    if not root.is_dir():
        return
    for current, _dirs, _files in os.walk(root, topdown=False, followlinks=False):
        try:
            if Path(current) != root:
                Path(current).rmdir()
        except OSError:
            pass


def _sync_baseline(target: WatchTarget, current: Mapping[str, Mapping[str, Any]], changed: Iterable[str]) -> None:
    """Advance the accepted baseline copies for the given changed relatives."""
    target.baseline_dir.mkdir(parents=True, exist_ok=True)
    # Drop baseline copies that are no longer watched (deleted/extension change).
    for root, dirs, names in os.walk(target.baseline_dir, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
        for name in names:
            path = Path(root) / name
            try:
                rel = path.relative_to(target.baseline_dir).as_posix()
            except ValueError:
                continue
            if rel not in current:
                try:
                    path.unlink()
                except OSError:
                    pass
    for rel in changed:
        dest = _baseline_path(target, rel)
        info = current.get(rel)
        if info is None:
            try:
                if dest.is_symlink():
                    dest.unlink()
                elif dest.exists():
                    dest.unlink()
            except OSError:
                pass
            continue
        xml_store.atomic_write_bytes(dest, info["bytes"])
    _prune_empty_dirs(target.baseline_dir)


# --------------------------------------------------------------------------- #
# Scan collection and diffing
# --------------------------------------------------------------------------- #


def _collect_current(target: WatchTarget, warnings: list[str]) -> dict[str, dict[str, Any]]:
    """Return ``rel -> {size, mtime_ns, sha256, bytes, path}`` for watched files."""
    current: dict[str, dict[str, Any]] = {}
    seen_resolved: set[str] = set()

    def add(rel: str, path: Path) -> None:
        try:
            rel = safe_rel(rel)
            if path.is_symlink():
                warnings.append(f"跳过符号链接: {path}")
                return
            stat = path.stat()
            if not path.is_file():
                return
            data = path.read_bytes()
        except (OSError, UsageError) as exc:
            warnings.append(f"读取失败，跳过 {path}: {exc}")
            return
        try:
            resolved = str(path.resolve())
        except OSError:
            resolved = str(path)
        if resolved in seen_resolved:
            return
        seen_resolved.add(resolved)
        current[rel] = {
            "size": len(data),
            "mtime_ns": int(stat.st_mtime_ns),
            "sha256": _sha256(data),
            "bytes": data,
            "path": path,
        }

    add(target.project_file.name, target.project_file)

    companion = target.companion_dir
    if companion.is_symlink():
        warnings.append(f"跳过符号链接目录: {companion}")
    elif companion.is_dir():
        exts = set(target.extensions)
        for root, dirs, files in os.walk(companion, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not (Path(root) / d).is_symlink())
            for name in sorted(files):
                path = Path(root) / name
                if path.suffix.lower() not in exts:
                    continue
                try:
                    rel = (Path(companion.name) / path.relative_to(companion)).as_posix()
                except ValueError:
                    continue
                add(rel, path)
    return current


def _decode_text(data: bytes | None) -> tuple[str | None, str | None]:
    if data is None:
        return None, None
    if b"\x00" in data:
        return None, None
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return None, None


def _render_patch(changes: Sequence[Mapping[str, Any]]) -> tuple[str, dict[str, int]]:
    """Render a combined unified diff; binary payloads are reported, not decoded."""
    parts: list[str] = []
    added = removed = text_files = binary_files = 0
    for change in changes:
        rel = str(change["path"])
        before = change.get("before_bytes")
        after = change.get("after_bytes")
        before_text, _ = _decode_text(before)
        after_text, _ = _decode_text(after)
        if (before is not None and before_text is None) or (after is not None and after_text is None):
            binary_files += 1
            parts.append(f"--- a/{rel}\n+++ b/{rel}\nBinary files differ\n")
            continue
        text_files += 1
        diff_lines = list(
            difflib.unified_diff(
                (before_text or "").splitlines(),
                (after_text or "").splitlines(),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                lineterm="",
            )
        )
        for line in diff_lines:
            if line.startswith(("+++", "---")):
                continue
            if line.startswith("+"):
                added += 1
            elif line.startswith("-"):
                removed += 1
        if diff_lines:
            parts.append("\n".join(diff_lines) + "\n")
        else:
            parts.append(f"--- a/{rel}\n+++ b/{rel}\n(no textual difference)\n")
    summary = {
        "files_changed": len(changes),
        "text_files": text_files,
        "binary_files": binary_files,
        "added_lines": added,
        "removed_lines": removed,
    }
    return "".join(parts), summary


def _props_of_block(block: str) -> dict[str, str]:
    return {name: value for name, value in xml_store.props_of(block)}


def _component_scopes(block: str) -> dict[str, dict[str, str]]:
    scopes: dict[str, dict[str, str]] = {"": _props_of_block(block)}
    for slot_name, slot_block in xml_store.child_blocks(block):
        scopes[slot_name] = _props_of_block(slot_block)
    return scopes


def xml_parameter_diff(before_text: str, after_text: str) -> list[dict[str, Any]]:
    """Compare two MVP project XML texts at component/property granularity.

    Returns rows shaped ``{"component", "attribute", "before", "after"}``.
    Child-slot properties use ``"<component>:<slot>"`` as the component label.
    ``None`` means the component/property only exists on the other side.
    Raises ``ValidationError`` when either document cannot be parsed.
    """
    before_comps = xml_store.top_component_map(before_text or "")
    after_comps = xml_store.top_component_map(after_text or "")
    rows: list[dict[str, Any]] = []
    for comp in sorted(set(before_comps) | set(after_comps)):
        before_scopes = _component_scopes(before_comps[comp]) if comp in before_comps else {}
        after_scopes = _component_scopes(after_comps[comp]) if comp in after_comps else {}
        for scope in sorted(set(before_scopes) | set(after_scopes)):
            before_props = before_scopes.get(scope, {})
            after_props = after_scopes.get(scope, {})
            label = comp if not scope else f"{comp}:{scope}"
            for attribute in sorted(set(before_props) | set(after_props)):
                before_value = before_props.get(attribute)
                after_value = after_props.get(attribute)
                if before_value != after_value:
                    rows.append({
                        "component": label,
                        "attribute": attribute,
                        "before": before_value,
                        "after": after_value,
                    })
    return rows


def _public_files(current: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        rel: {
            "size": int(info["size"]),
            "mtime_ns": int(info["mtime_ns"]),
            "sha256": str(info["sha256"]),
        }
        for rel, info in sorted(current.items())
    }


# --------------------------------------------------------------------------- #
# Expected-change markers and the vcli grace window
# --------------------------------------------------------------------------- #


def _pending_expected(state: Mapping[str, Any] | None, now: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for record in (state or {}).get("expected") or ():
        if not isinstance(record, Mapping):
            continue
        try:
            expires = float(record.get("expires_epoch") or 0.0)
        except (TypeError, ValueError):
            continue
        if expires < now:
            continue
        out.append(dict(record))
    return out


def _apply_expected(
    pending: Sequence[Mapping[str, Any]],
    changes: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Consume expected markers matching changed files; return kept/suppressed/remaining."""
    remaining = [dict(record) for record in pending]
    kept: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for change in changes:
        matched: dict[str, Any] | None = None
        for record in remaining:
            marker_path = record.get("path")
            marker_hash = str(record.get("sha256") or "").lower()
            if (marker_path and str(marker_path) == change["path"]) or (
                marker_hash and marker_hash == change.get("sha_after")
            ):
                matched = record
                break
        if matched is not None:
            remaining.remove(matched)
            suppressed.append({
                "path": change["path"],
                "reason": "expected_marker",
                "marker": {
                    "path": matched.get("path"),
                    "sha256": matched.get("sha256"),
                },
            })
        else:
            kept.append(change)
    return kept, suppressed, remaining


def _recent_vcli_mutation(
    cfg: RuntimeConfig,
    project: str,
    grace_seconds: float,
    now_epoch: float,
) -> dict[str, Any] | None:
    """Find a recent real vcli mutation for ``project`` inside the grace window.

    Sentinel/watch audit events (``watch.*`` / ``external.change``) are ignored
    so the sentinel never suppresses itself.
    """
    if grace_seconds <= 0:
        return None
    since_hours = max(float(grace_seconds) / 3600.0, 1e-9)
    cutoff = now_epoch - float(grace_seconds)
    try:
        events = hs.query_events(
            cfg,
            project=project,
            mutating_only=True,
            since_hours=since_hours,
            limit=50,
        )
    except UsageError:
        return None
    for event in events:
        op = str(event.get("op") or "")
        if event.get("external") or op == EXTERNAL_OP or op.startswith("watch."):
            continue
        try:
            ts = float(event.get("ts_epoch") or 0.0)
        except (TypeError, ValueError):
            continue
        if ts >= cutoff:
            return event
    return None


# --------------------------------------------------------------------------- #
# Event snapshot writer
# --------------------------------------------------------------------------- #


def _write_event(
    cfg: RuntimeConfig,
    target: WatchTarget,
    changes: Sequence[dict[str, Any]],
    *,
    parameter_diff: Sequence[Mapping[str, Any]],
    diff_summary: Mapping[str, Any],
    patch_text: str,
    suppressed: Sequence[Mapping[str, Any]],
    warnings: Sequence[str],
    now_epoch: float,
) -> tuple[Path, dict[str, Any] | None]:
    stamp = _utc_stamp(now_epoch)
    snapshot_id = uuid.uuid4().hex[:8]
    event_dir = target.events_dir / f"{stamp}_{snapshot_id}"
    while event_dir.exists():  # pragma: no cover - astronomically unlikely
        snapshot_id = uuid.uuid4().hex[:8]
        event_dir = target.events_dir / f"{stamp}_{snapshot_id}"
    before_dir = event_dir / "before"
    after_dir = event_dir / "after"
    before_dir.mkdir(parents=True, exist_ok=True)
    after_dir.mkdir(parents=True, exist_ok=True)

    file_rows: list[dict[str, Any]] = []
    for change in changes:
        rel = str(change["path"])
        before = change.get("before_bytes")
        after = change.get("after_bytes")
        if before is not None:
            xml_store.atomic_write_bytes(before_dir.joinpath(*rel.split("/")), before)
        if after is not None:
            xml_store.atomic_write_bytes(after_dir.joinpath(*rel.split("/")), after)
        file_rows.append({
            "path": rel,
            "status": change["status"],
            "size_before": len(before) if before is not None else None,
            "size_after": len(after) if after is not None else None,
            "sha256_before": _sha256(before) if before is not None else None,
            "sha256_after": _sha256(after) if after is not None else None,
            "before_snapshot": f"before/{rel}" if before is not None else None,
            "after_snapshot": f"after/{rel}" if after is not None else None,
        })

    patch_path = event_dir / "diff.patch"
    xml_store.atomic_write_bytes(patch_path, patch_text.encode("utf-8"))

    ts = _iso(now_epoch)
    meta: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": snapshot_id,
        "event_id": None,
        "ts": ts,
        "ts_epoch": round(float(now_epoch), 3),
        "project": target.project,
        "project_file": str(target.project_file),
        "companion_dir": str(target.companion_dir),
        "source": SOURCE,
        "op": EXTERNAL_OP,
        "dispatch": "watch",
        "files": file_rows,
        "parameter_diff": list(parameter_diff),
        "diff_summary": dict(diff_summary),
        "diff_patch": "diff.patch",
        "suppressed": list(suppressed),
        "warnings": list(warnings),
        "before_dir": str(before_dir),
        "after_dir": str(after_dir),
    }

    data: dict[str, Any] = {
        "project": target.project,
        "source": SOURCE,
        "external": True,
        "effect_tier": "applied_to_disk",
        "snapshot_dir": str(event_dir),
        "changed_files": [row["path"] for row in file_rows],
        "parameter_diff": list(parameter_diff),
        "diff_summary": dict(diff_summary),
        "warnings": list(warnings),
    }
    extra: dict[str, Any] = {
        "external": True,
        "source": SOURCE,
        "project_file": str(target.project_file),
        "companion_dir": str(target.companion_dir),
        "snapshot_dir": str(event_dir),
        "before_dir": str(before_dir),
        "after_dir": str(after_dir),
        "diff_patch": str(patch_path),
        "changed_files": [row["path"] for row in file_rows],
        "files": file_rows,
        "parameter_diff": list(parameter_diff),
        "diff_summary": dict(diff_summary),
        "suppressed": list(suppressed),
        "warnings": list(warnings),
    }
    event = hs.record_event(
        cfg,
        op=EXTERNAL_OP,
        dispatch="watch",
        returncode=0,
        phase="ok",
        data=data,
        extra=extra,
    )
    if event is not None:
        meta["event_id"] = event.get("event_id")
    _write_json(event_dir / "meta.json", meta)
    return event_dir, event


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def watch_status(
    cfg: RuntimeConfig,
    project: str,
    *,
    extensions: str | Iterable[str] | None = None,
    recent_limit: int = 10,
) -> dict[str, Any]:
    """Read-only view of the accepted baseline and recent external events."""
    if recent_limit < 0:
        raise UsageError("--recent 不能为负数")
    target = resolve_watch_target(cfg, project, extensions=extensions)
    state = _read_state(target.state_file)
    if state and state.get("extensions") and extensions is None:
        try:
            target = replace(target, extensions=normalize_extensions(state["extensions"]))
        except UsageError:
            pass
    files = dict((state or {}).get("files") or {})
    baseline_files: list[str] = []
    if target.baseline_dir.is_dir():
        for root, dirs, names in os.walk(target.baseline_dir, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not (Path(root) / d).is_symlink())
            for name in sorted(names):
                path = Path(root) / name
                if path.is_symlink():
                    continue
                baseline_files.append(path.relative_to(target.baseline_dir).as_posix())
    recent = hs.query_events(
        cfg,
        project=target.project,
        op=EXTERNAL_OP,
        limit=max(1, int(recent_limit)),
    )
    brief = [
        {
            "event_id": event.get("event_id"),
            "ts": event.get("ts"),
            "changed_files": (event.get("extra") or {}).get("files")
            and [row.get("path") for row in (event.get("extra") or {}).get("files") or []],
            "parameter_diff_count": len((event.get("extra") or {}).get("parameter_diff") or []),
            "snapshot_dir": (event.get("extra") or {}).get("snapshot_dir"),
            "diff_summary": (event.get("extra") or {}).get("diff_summary"),
        }
        for event in recent
    ]
    event_dirs: list[str] = []
    if target.events_dir.is_dir():
        event_dirs = sorted(
            path.name for path in target.events_dir.iterdir() if path.is_dir()
        )[-max(0, int(recent_limit)):]
    return {
        "project": target.project,
        "project_file": str(target.project_file),
        "companion_dir": str(target.companion_dir),
        "extensions": list(target.extensions),
        "watch_dir": str(target.watch_dir),
        "state_file": str(target.state_file),
        "baseline_dir": str(target.baseline_dir),
        "events_dir": str(target.events_dir),
        "initialized": bool(state and state.get("initialized")),
        "last_scan": (state or {}).get("last_scan"),
        "last_event_id": (state or {}).get("last_event_id"),
        "file_count": len(files),
        "files": [
            {
                "path": rel,
                "size": int(info.get("size") or 0),
                "mtime_ns": int(info.get("mtime_ns") or 0),
                "sha256": info.get("sha256"),
            }
            for rel, info in sorted(files.items())
        ],
        "baseline_file_count": len(baseline_files),
        "pending_expected_count": len(_pending_expected(state, time.time())),
        "event_dirs": event_dirs,
        "recent_events": brief,
        "effect_tier": "none",
        "persisted_to_disk": False,
    }


def scan_once(
    cfg: RuntimeConfig,
    project: str,
    *,
    extensions: str | Iterable[str] | None = None,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """Run one scan: snapshot changes, record ``external.change``, advance baseline."""
    if float(grace_seconds) < 0:
        raise UsageError("--grace-seconds 不能为负数")
    with _SCAN_LOCK:
        target = resolve_watch_target(cfg, project, extensions=extensions)
        state = _read_state(target.state_file)
        if extensions is None and state and state.get("extensions"):
            try:
                target = replace(target, extensions=normalize_extensions(state["extensions"]))
            except UsageError:
                pass
        now_epoch = float(time.time() if now is None else now)
        warnings: list[str] = []
        current = _collect_current(target, warnings)
        prev_files: dict[str, Any] = dict((state or {}).get("files") or {})
        initialized = bool(state and state.get("initialized"))
        if initialized and not target.baseline_dir.is_dir():
            warnings.append("baseline 目录缺失，重新初始化")
            initialized = False

        # First scan (or lost baseline): accept current files silently.
        if not initialized:
            prior_expected = _pending_expected(state, now_epoch)
            _sync_baseline(target, current, current.keys())
            new_state = {
                "schema_version": SCHEMA_VERSION,
                "project": target.project,
                "project_file": str(target.project_file),
                "companion_dir": str(target.companion_dir),
                "extensions": list(target.extensions),
                "initialized": True,
                "last_scan": _iso(now_epoch),
                "last_scan_epoch": round(now_epoch, 3),
                "last_event_id": (state or {}).get("last_event_id"),
                "files": _public_files(current),
                "expected": prior_expected,
            }
            _write_json(target.state_file, new_state)
            return {
                "project": target.project,
                "project_file": str(target.project_file),
                "companion_dir": str(target.companion_dir),
                "extensions": list(target.extensions),
                "watch_dir": str(target.watch_dir),
                "state_file": str(target.state_file),
                "baseline_dir": str(target.baseline_dir),
                "events_dir": str(target.events_dir),
                "initialized": True,
                "initialized_baseline": True,
                "last_scan": new_state["last_scan"],
                "last_event_id": new_state["last_event_id"],
                "detected_count": 0,
                "changed_count": 0,
                "detected_files": [],
                "changed_files": [],
                "suppressed": [],
                "event_id": None,
                "snapshot_dir": None,
                "diff_patch": None,
                "parameter_diff": [],
                "diff_summary": {
                    "files_changed": 0,
                    "text_files": 0,
                    "binary_files": 0,
                    "added_lines": 0,
                    "removed_lines": 0,
                },
                "warnings": warnings,
                "files": _public_files(current),
                "effect_tier": "applied_to_disk",
                "persisted_to_disk": True,
            }

        # Build the change set from state fingerprints (content-addressed).
        raw_changes: list[dict[str, Any]] = []
        for rel in sorted(set(prev_files) | set(current)):
            previous = prev_files.get(rel)
            present = current.get(rel)
            if present is None:
                status = "removed"
            elif previous is None:
                status = "added"
            elif str(previous.get("sha256") or "") != present["sha256"]:
                status = "modified"
            else:
                continue
            before_bytes = _read_baseline(target, rel) if previous is not None else None
            if previous is not None and before_bytes is None:
                warnings.append(f"baseline 快照缺失: {rel}")
            after_bytes = present["bytes"] if present is not None else None
            raw_changes.append({
                "path": rel,
                "status": status,
                "before_bytes": before_bytes,
                "after_bytes": after_bytes,
                "sha_before": str(previous.get("sha256")) if previous and previous.get("sha256") else None,
                "sha_after": present["sha256"] if present is not None else None,
            })

        if not raw_changes:
            new_state = {
                "schema_version": SCHEMA_VERSION,
                "project": target.project,
                "project_file": str(target.project_file),
                "companion_dir": str(target.companion_dir),
                "extensions": list(target.extensions),
                "initialized": True,
                "last_scan": _iso(now_epoch),
                "last_scan_epoch": round(now_epoch, 3),
                "last_event_id": (state or {}).get("last_event_id"),
                "files": _public_files(current),
                "expected": _pending_expected(state, now_epoch),
            }
            _write_json(target.state_file, new_state)
            return {
                "project": target.project,
                "project_file": str(target.project_file),
                "companion_dir": str(target.companion_dir),
                "extensions": list(target.extensions),
                "watch_dir": str(target.watch_dir),
                "state_file": str(target.state_file),
                "baseline_dir": str(target.baseline_dir),
                "events_dir": str(target.events_dir),
                "initialized": True,
                "initialized_baseline": False,
                "last_scan": new_state["last_scan"],
                "last_event_id": new_state["last_event_id"],
                "detected_count": 0,
                "changed_count": 0,
                "detected_files": [],
                "changed_files": [],
                "suppressed": [],
                "event_id": None,
                "snapshot_dir": None,
                "diff_patch": None,
                "parameter_diff": [],
                "diff_summary": {
                    "files_changed": 0,
                    "text_files": 0,
                    "binary_files": 0,
                    "added_lines": 0,
                    "removed_lines": 0,
                },
                "warnings": warnings,
                "files": _public_files(current),
                "effect_tier": "applied_to_disk",
                "persisted_to_disk": True,
            }

        pending_expected = _pending_expected(state, now_epoch)
        event_changes, expected_suppressed, remaining_expected = _apply_expected(
            pending_expected, raw_changes
        )
        suppressed: list[dict[str, Any]] = list(expected_suppressed)

        # Project-level vcli grace window: a recent real CLI mutation means the
        # change is probably ours; silently accept the new baseline.
        if event_changes:
            grace_event = _recent_vcli_mutation(cfg, target.project, float(grace_seconds), now_epoch)
            if grace_event is not None:
                for change in event_changes:
                    suppressed.append({
                        "path": change["path"],
                        "reason": "vcli_grace",
                        "event_id": grace_event.get("event_id"),
                        "op": grace_event.get("op"),
                        "ts": grace_event.get("ts"),
                    })
                event_changes = []

        parameter_diff: list[dict[str, Any]] = []
        for change in event_changes:
            rel = str(change["path"])
            if not rel.lower().endswith(".xml"):
                continue
            before_text, _ = _decode_text(change.get("before_bytes"))
            after_text, _ = _decode_text(change.get("after_bytes"))
            if (change.get("before_bytes") is not None and before_text is None) or (
                change.get("after_bytes") is not None and after_text is None
            ):
                warnings.append(f"XML 无法按 UTF-8/GBK 解码，跳过参数级 diff: {rel}")
                continue
            try:
                parameter_diff.extend(xml_parameter_diff(before_text or "", after_text or ""))
            except Exception as exc:  # malformed XML must not kill the sentinel
                warnings.append(f"XML 参数级 diff 解析失败 {rel}: {exc}")

        patch_text, diff_summary = _render_patch(event_changes)
        event_id: str | None = None
        snapshot_dir: str | None = None
        if event_changes:
            event_dir, event = _write_event(
                cfg,
                target,
                event_changes,
                parameter_diff=parameter_diff,
                diff_summary=diff_summary,
                patch_text=patch_text,
                suppressed=suppressed,
                warnings=warnings,
                now_epoch=now_epoch,
            )
            snapshot_dir = str(event_dir)
            event_id = event.get("event_id") if event else None

        _sync_baseline(target, current, [change["path"] for change in raw_changes])
        new_state = {
            "schema_version": SCHEMA_VERSION,
            "project": target.project,
            "project_file": str(target.project_file),
            "companion_dir": str(target.companion_dir),
            "extensions": list(target.extensions),
            "initialized": True,
            "last_scan": _iso(now_epoch),
            "last_scan_epoch": round(now_epoch, 3),
            "last_event_id": event_id or (state or {}).get("last_event_id"),
            "files": _public_files(current),
            "expected": remaining_expected,
        }
        _write_json(target.state_file, new_state)

        return {
            "project": target.project,
            "project_file": str(target.project_file),
            "companion_dir": str(target.companion_dir),
            "extensions": list(target.extensions),
            "watch_dir": str(target.watch_dir),
            "state_file": str(target.state_file),
            "baseline_dir": str(target.baseline_dir),
            "events_dir": str(target.events_dir),
            "initialized": True,
            "initialized_baseline": False,
            "last_scan": new_state["last_scan"],
            "last_event_id": new_state["last_event_id"],
            "detected_count": len(raw_changes),
            "changed_count": len(event_changes),
            "detected_files": [change["path"] for change in raw_changes],
            "changed_files": [change["path"] for change in event_changes],
            "suppressed": suppressed,
            "event_id": event_id,
            "snapshot_dir": snapshot_dir,
            "diff_patch": str(Path(snapshot_dir) / "diff.patch") if snapshot_dir else None,
            "parameter_diff": parameter_diff,
            "diff_summary": diff_summary,
            "warnings": warnings,
            "files": _public_files(current),
            "effect_tier": "applied_to_disk",
            "persisted_to_disk": True,
        }


def run_watch(
    cfg: RuntimeConfig,
    project: str,
    *,
    interval: float = 2.0,
    once: bool = False,
    max_scans: int | None = None,
    extensions: str | Iterable[str] | None = None,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    stop_event: Any = None,
    on_scan: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Foreground watch loop; designed to be hosted by a daemon/Runner process."""
    interval = float(interval)
    if interval <= 0:
        raise UsageError("--interval 必须大于 0")
    if max_scans is not None and int(max_scans) <= 0:
        raise UsageError("--max-scans 必须大于 0")
    limit = 1 if once else (int(max_scans) if max_scans is not None else None)
    scans: list[dict[str, Any]] = []
    stop_reason = "running"
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                stop_reason = "stop_event"
                break
            result = scan_once(
                cfg,
                project,
                extensions=extensions,
                grace_seconds=grace_seconds,
            )
            scans.append(result)
            if on_scan is not None:
                try:
                    on_scan(result)
                except Exception:
                    pass
            if limit is not None and len(scans) >= limit:
                stop_reason = "once" if once else "max_scans"
                break
            deadline = time.monotonic() + interval
            while True:
                if stop_event is not None and stop_event.is_set():
                    stop_reason = "stop_event"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(remaining, 0.1))
            if stop_reason == "stop_event":
                break
    except KeyboardInterrupt:
        stop_reason = "interrupt"
    return {
        "project": scans[0]["project"] if scans else str(project),
        "interval": interval,
        "once": bool(once),
        "max_scans": int(max_scans) if max_scans is not None else None,
        "scan_count": len(scans),
        "stopped_by": stop_reason,
        "initialized_baseline": bool(scans and scans[0].get("initialized_baseline")),
        "changed_count": sum(int(scan.get("changed_count") or 0) for scan in scans),
        "detected_count": sum(int(scan.get("detected_count") or 0) for scan in scans),
        "event_ids": [scan["event_id"] for scan in scans if scan.get("event_id")],
        "scans": scans,
        "effect_tier": "applied_to_disk",
        "persisted_to_disk": True,
    }


def _normalize_expected_path(target: WatchTarget, raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        raise UsageError("expected 路径不能为空")
    path = Path(text)
    try:
        if path.is_absolute():
            rel = path.resolve().relative_to(target.project_file.parent.resolve()).as_posix()
            return safe_rel(rel)
        rel = safe_rel(text)
        if "/" not in rel and "\\" not in text:
            candidate = target.companion_dir / rel
            if candidate.exists() and not candidate.is_symlink():
                return safe_rel(f"{target.companion_dir.name}/{rel}")
        return rel
    except ValueError as exc:
        raise UsageError(f"expected 路径不在工程目录内: {text}") from exc


def mark_expected(
    cfg: RuntimeConfig,
    project: str,
    *,
    paths: Sequence[str] | None = None,
    hashes: Sequence[str] | None = None,
    ttl_seconds: float = 60.0,
) -> dict[str, Any]:
    """Mark future changes as expected (silently accepted) for ``ttl_seconds``.

    ``paths`` are watch-relative paths (e.g. ``Demo.xml`` / ``Demo/u1.c``);
    absolute paths under the project directory are also accepted.  ``hashes``
    are SHA-256 digests of the *new* content.  Markers are one-shot and expire.
    """
    ttl = float(ttl_seconds)
    if ttl <= 0:
        raise UsageError("ttl_seconds 必须大于 0")
    target = resolve_watch_target(cfg, project)
    path_list = [str(item) for item in (paths or ()) if str(item).strip()]
    hash_list = [str(item).strip().lower() for item in (hashes or ()) if str(item).strip()]
    if not path_list and not hash_list:
        raise UsageError("mark_expected 至少需要一个路径或 sha256")
    for digest in hash_list:
        if not _SHA256_RE.fullmatch(digest):
            raise UsageError(f"sha256 格式非法: {digest!r}")

    state = _read_state(target.state_file) or {}
    now_epoch = time.time()
    records = _pending_expected(state, now_epoch)
    marked_paths: list[str] = []
    for item in path_list:
        rel = _normalize_expected_path(target, item)
        records.append({
            "path": rel,
            "sha256": None,
            "created_epoch": round(now_epoch, 3),
            "expires_epoch": round(now_epoch + ttl, 3),
        })
        marked_paths.append(rel)
    for digest in hash_list:
        records.append({
            "path": None,
            "sha256": digest,
            "created_epoch": round(now_epoch, 3),
            "expires_epoch": round(now_epoch + ttl, 3),
        })
    state.update({
        "schema_version": SCHEMA_VERSION,
        "project": target.project,
        "project_file": str(target.project_file),
        "companion_dir": str(target.companion_dir),
        "extensions": list(target.extensions),
        "expected": records,
    })
    state.setdefault("initialized", bool(state.get("files")))
    state.setdefault("files", {})
    _write_json(target.state_file, state)
    return {
        "project": target.project,
        "state_file": str(target.state_file),
        "marked_paths": marked_paths,
        "marked_hashes": hash_list,
        "pending_count": len(records),
        "ttl_seconds": ttl,
    }
