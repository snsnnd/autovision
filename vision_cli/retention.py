"""Periodic disk retention for Edge logs, old releases and monitor samples.

All defaults are intentionally conservative.  Callers may override limits via
``<state_dir>/retention.json``; state/credentials are never touched here.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import DEFAULT_BIN_DIR, HARNESS_ROOT, RuntimeConfig

DEFAULTS: dict[str, Any] = {
    "interval_s": 3600,
    "log_keep_days": 14,
    "log_max_bytes": 200 * 1024 * 1024,
    "releases_keep": 2,
    "samples_max_rows": 200_000,
    "captures_keep_days": 30,
}

_LOG_RE = re.compile(r"^(\d{8})\.log$")


def _int_option(raw: dict[str, Any], key: str, *, minimum: int) -> int:
    try:
        value = int(raw.get(key, DEFAULTS[key]))
    except (TypeError, ValueError):
        value = int(DEFAULTS[key])
    return max(minimum, value)


def load_retention(cfg: RuntimeConfig) -> dict[str, Any]:
    options = dict(DEFAULTS)
    path = cfg.state_dir / "retention.json"
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            options["interval_s"] = _int_option(raw, "interval_s", minimum=60)
            options["log_keep_days"] = _int_option(raw, "log_keep_days", minimum=1)
            options["log_max_bytes"] = _int_option(raw, "log_max_bytes", minimum=1024 * 1024)
            options["releases_keep"] = _int_option(raw, "releases_keep", minimum=1)
            options["samples_max_rows"] = _int_option(raw, "samples_max_rows", minimum=1000)
            options["captures_keep_days"] = _int_option(raw, "captures_keep_days", minimum=1)
    return options


def _remove_path(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        if path.is_dir():
            size = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
            shutil.rmtree(path)
        else:
            size = path.stat().st_size
            path.unlink()
        return size
    except OSError:
        return 0


def prune_logs(
    log_dir: Path,
    *,
    keep_days: int,
    max_bytes: int,
    apply: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    today = (now or datetime.now()).date()
    cutoff = today - timedelta(days=max(0, keep_days))
    entries: list[tuple[Any, Path, int]] = []
    for path in log_dir.glob("*.log") if log_dir.is_dir() else []:
        match = _LOG_RE.match(path.name)
        if not match:
            continue
        try:
            day = datetime.strptime(match.group(1), "%Y%m%d").date()
            size = path.stat().st_size
        except (ValueError, OSError):
            continue
        entries.append((day, path, size))
    entries.sort(key=lambda item: (item[0], item[1].name))
    removed: list[str] = []
    freed = 0
    kept: list[tuple[Any, Path, int]] = []
    for day, path, size in entries:
        is_today = day == today
        if not is_today and day < cutoff:
            if not apply or _remove_path(path):
                removed.append(path.name)
                freed += size
        else:
            kept.append((day, path, size))
    total = sum(size for _, _, size in kept)
    for day, path, size in list(kept):
        if total <= max_bytes:
            break
        if day == today:
            continue
        if not apply or _remove_path(path):
            removed.append(path.name)
            freed += size
            total -= size
    return {
        "removed": removed,
        "removed_count": len(removed),
        "freed_bytes": freed,
    }


def prune_releases(
    releases_dir: Path,
    *,
    keep: int,
    current: str,
    apply: bool,
    updates_dir: Path | None = None,
) -> dict[str, Any]:
    keep = max(1, int(keep))
    removed: list[str] = []
    if releases_dir.is_dir():
        directories = [p for p in releases_dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
        directories.sort(key=lambda p: p.stat().st_mtime_ns if p.exists() else 0, reverse=True)
        protected = {current} | {p.name for p in directories[:keep]}
        for directory in directories:
            if directory.name in protected:
                continue
            if apply:
                _remove_path(directory)
            removed.append(directory.name)
        # Leftover staging/backup directories from interrupted upgrades.
        stale_before = time.time() - 24 * 3600
        for entry in releases_dir.iterdir():
            if not entry.is_dir() or not entry.name.startswith("."):
                continue
            try:
                old = entry.stat().st_mtime < stale_before
            except OSError:
                old = False
            if old:
                if apply:
                    _remove_path(entry)
                removed.append(entry.name)
    # Old downloaded runtime packages are no longer needed after switching.
    if updates_dir and updates_dir.is_dir():
        for entry in sorted(updates_dir.iterdir()):
            if entry.name in ("last.json", current):
                continue
            if apply:
                _remove_path(entry)
            removed.append(f"updates/{entry.name}")
    return {"removed": removed, "removed_count": len(removed)}


def prune_samples(
    state_dir: Path,
    *,
    max_rows: int,
    apply: bool,
) -> dict[str, Any]:
    root = state_dir / "edge_monitor"
    deleted = 0
    databases = 0
    for db_path in sorted(root.glob("*/samples.db")) if root.is_dir() else []:
        databases += 1
        try:
            with closing(sqlite3.connect(db_path, timeout=3.0)) as db:
                has_table = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='samples'"
                ).fetchone()
                if not has_table:
                    continue
                row = db.execute(
                    "SELECT id FROM samples ORDER BY id DESC LIMIT 1 OFFSET ?", (max_rows,)
                ).fetchone()
                if row is None:
                    continue
                cutoff_id = int(row[0])
                before = db.total_changes
                if apply:
                    with db:
                        db.execute("DELETE FROM samples WHERE id<=?", (cutoff_id,))
                    deleted += max(0, db.total_changes - before)
                else:
                    deleted += int(
                        db.execute("SELECT COUNT(*) FROM samples WHERE id<=?", (cutoff_id,)).fetchone()[0]
                    )
                wal = db_path.with_name(db_path.name + "-wal")
                if apply and (deleted or (wal.is_file() and wal.stat().st_size > 16 * 1024 * 1024)):
                    try:
                        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except sqlite3.Error:
                        pass
        except sqlite3.Error:
            continue
    return {"databases": databases, "rows_pruned": deleted}


def prune_captures(
    state_dir: Path,
    *,
    keep_days: int,
    apply: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    cutoff = time.time() - max(1, int(keep_days)) * 86400
    removed = 0
    freed = 0
    root = state_dir / "edge_monitor"
    for folder in sorted(root.glob("*/captures")) if root.is_dir() else []:
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            if not path.is_file():
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_mtime >= cutoff:
                continue
            if apply:
                try:
                    path.unlink()
                except OSError:
                    continue
            removed += 1
            freed += st.st_size
    return {"removed_count": removed, "freed_bytes": freed}


def _resolve_edge_root(cfg: RuntimeConfig, edge_root: str | Path | None) -> Path | None:
    if edge_root is not None:
        candidate = Path(edge_root).expanduser().resolve()
        return candidate if (candidate / "current.txt").is_file() else None
    parent = cfg.state_dir.parent
    if (parent / "current.txt").is_file() and (parent / "releases").is_dir():
        return parent
    return None


def run_retention(
    cfg: RuntimeConfig,
    *,
    apply: bool = True,
    now: datetime | None = None,
    edge_root: str | Path | None = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run log/release/monitor-sample retention once."""
    opts = {**load_retention(cfg), **(options or {})}
    # Never prune the developer's canonical bin directory or repository .state.
    protected_logs = (DEFAULT_BIN_DIR / "log").resolve()
    dev_state = (HARNESS_ROOT / ".state").resolve()
    log_dir = cfg.log_dir.resolve()
    state_dir = cfg.state_dir.resolve()
    protect_logs = log_dir == protected_logs or protected_logs in log_dir.parents
    protect_state = state_dir == dev_state or dev_state in state_dir.parents
    if protect_logs:
        logs = {"removed": [], "removed_count": 0, "freed_bytes": 0, "skipped": "protected_bin_dir"}
    else:
        logs = prune_logs(
            log_dir,
            keep_days=int(opts["log_keep_days"]),
            max_bytes=int(opts["log_max_bytes"]),
            apply=apply,
            now=now,
        )
    root = _resolve_edge_root(cfg, edge_root)
    if root is not None:
        current = ""
        try:
            current = (root / "current.txt").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        releases = prune_releases(
            root / "releases",
            keep=int(opts["releases_keep"]),
            current=current,
            apply=apply,
            updates_dir=root / "updates",
        )
    else:
        releases = {"removed": [], "removed_count": 0}
    samples = (
        {"databases": 0, "rows_pruned": 0, "skipped": "protected_state"}
        if protect_state else prune_samples(
            state_dir,
            max_rows=int(opts["samples_max_rows"]),
            apply=apply,
        )
    )
    captures = (
        {"removed_count": 0, "freed_bytes": 0, "skipped": "protected_state"}
        if protect_state else prune_captures(
            state_dir,
            keep_days=int(opts["captures_keep_days"]),
            apply=apply,
            now=now,
        )
    )
    return {
        "applied": bool(apply),
        "logs": logs,
        "releases": releases,
        "samples": samples,
        "captures": captures,
        "removed_count": (
            logs["removed_count"] + releases["removed_count"]
            + samples["rows_pruned"] + captures["removed_count"]
        ),
    }


def maybe_run_retention(
    cfg: RuntimeConfig,
    *,
    interval_s: float | None = None,
    now_wall: float | None = None,
    edge_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run retention only for an installed Edge root and when due."""
    root = _resolve_edge_root(cfg, edge_root)
    if root is None:
        # Development/test state directories do not carry an Edge install
        # marker; never auto-prune logs or samples against unrelated bins.
        return {"skipped": True, "reason": "not_edge_install"}
    opts = load_retention(cfg)
    interval = float(opts["interval_s"] if interval_s is None else interval_s)
    now_ts = float(now_wall if now_wall is not None else time.time())
    state_path = cfg.state_dir / "retention_state.json"
    last = 0.0
    try:
        meta = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(meta, dict):
            last = float(meta.get("last_run") or 0)
    except (OSError, ValueError):
        last = 0.0
    if interval > 0 and last > 0 and now_ts - last < interval:
        return {"skipped": True, "next_due_in_s": round(interval - (now_ts - last), 1)}
    result = run_retention(cfg, apply=True, edge_root=root)
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "last_run": now_ts,
                    "removed_count": result["removed_count"],
                    "logs_removed": result["logs"]["removed_count"],
                    "releases_removed": result["releases"]["removed_count"],
                    "rows_pruned": result["samples"]["rows_pruned"],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, state_path)
    except OSError:
        pass
    return {**result, "skipped": False}
