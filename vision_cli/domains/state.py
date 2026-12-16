"""Resident `.state` disk inspection and safe retention garbage collection (`state`)."""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import history_store as hs
from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError

_MANAGED_BUCKETS = (
    "backups",
    "checkpoints",
    "cam_triggers",
    "persist_plans",
    "buffers",
    "flows",
    "history",
    "hub",
    "memos",
    "shares",
    "packages",
    "replays",
    "templates",
    "daemon",
    "tune_runs",
    "tune_workspaces",
    "experiments",
    "evidence",
)


def _dir_metrics(path: Path) -> tuple[int, int, str | None]:
    if not path.exists():
        return 0, 0, None
    if path.is_file():
        st = path.stat()
        iso = datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds")
        return 1, st.st_size, iso
    cnt = 0
    total = 0
    newest_ns = 0
    for f in path.rglob("*"):
        if f.is_file():
            try:
                st = f.stat()
            except OSError:
                continue
            cnt += 1
            total += st.st_size
            if st.st_mtime_ns > newest_ns:
                newest_ns = st.st_mtime_ns
    iso = datetime.fromtimestamp(newest_ns / 1e9).astimezone().isoformat(timespec="seconds") if newest_ns else None
    return cnt, total, iso


def state_status(cfg: RuntimeConfig) -> CommandResult:
    """Summarize disk usage and item counts across all `<state_dir>` domains."""
    root = cfg.state_dir
    buckets: list[dict[str, Any]] = []
    known = set(_MANAGED_BUCKETS)
    total_files = 0
    total_bytes = 0

    for name in _MANAGED_BUCKETS:
        p = root / name
        if not p.exists():
            continue
        cnt, b, latest = _dir_metrics(p)
        total_files += cnt
        total_bytes += b
        buckets.append({
            "bucket": name,
            "path": str(p),
            "files": cnt,
            "bytes": b,
            "mb": round(b / (1024 * 1024), 3),
            "latest_mtime": latest,
        })

    other_entries: list[str] = []
    other_files = 0
    other_bytes = 0
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if child.name in known:
                continue
            other_entries.append(child.name)
            cnt, b, _ = _dir_metrics(child)
            other_files += cnt
            other_bytes += b
    if other_entries:
        total_files += other_files
        total_bytes += other_bytes
        buckets.append({
            "bucket": "other",
            "path": str(root),
            "entries": other_entries[:30],
            "entries_count": len(other_entries),
            "files": other_files,
            "bytes": other_bytes,
            "mb": round(other_bytes / (1024 * 1024), 3),
        })

    buckets.sort(key=lambda x: (-x["bytes"], x["bucket"]))
    lines = [
        f"StateDir: {root} | total_files={total_files} total_mb={round(total_bytes / (1024 * 1024), 3)}"
    ]
    for b in buckets:
        lines.append(f"  {b['bucket']:14s} files={b['files']:5d} size={b['mb']:7.3f} MB")

    return CommandResult(
        data={
            "state_dir": str(root),
            "total_files": total_files,
            "total_bytes": total_bytes,
            "total_mb": round(total_bytes / (1024 * 1024), 3),
            "buckets": buckets,
        },
        text="\n".join(lines),
    )


def _prune_children(
    folder: Path,
    *,
    bucket: str,
    keep_last: int,
    apply: bool,
    only_glob: str | None = None,
) -> list[dict[str, Any]]:
    if keep_last < 0:
        raise UsageError(f"--keep-{bucket} 不能为负数")
    if not folder.is_dir():
        return []
    candidates = list(folder.glob(only_glob)) if only_glob else list(folder.iterdir())
    # Group share directory + .zip together by stem? Keep individual entries sorted newest first by mtime_ns
    candidates.sort(key=lambda p: p.stat().st_mtime_ns if p.exists() else 0, reverse=True)
    stale = candidates[keep_last:]
    actions: list[dict[str, Any]] = []
    for p in stale:
        _, b, _ = _dir_metrics(p)
        if apply:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=False)
            elif p.is_file():
                p.unlink()
        actions.append({
            "bucket": bucket,
            "path": str(p),
            "bytes": b,
            "removed": bool(apply),
        })
    return actions


def state_gc(
    cfg: RuntimeConfig,
    *,
    keep_backups: int = 10,
    keep_checkpoints: int = 20,
    keep_shares: int = 5,
    keep_history: int = 500,
    keep_tune_runs: int = 20,
    keep_tune_workspaces: int = 3,
    keep_evidence: int = 50,
    purge_replays: bool = False,
    apply: bool = False,
) -> CommandResult:
    """Safely prune stale backups, checkpoints, shares, replays, tune runs/workspaces, evidence, and old history (never touches memos/flows/pinned buffers)."""
    if keep_history < 0:
        raise UsageError("--keep-history 不能为负数")
    if keep_tune_workspaces < 0:
        raise UsageError("--keep-tune-workspaces 不能为负数")

    actions: list[dict[str, Any]] = []
    actions.extend(_prune_children(cfg.backup_dir, bucket="backups", keep_last=keep_backups, apply=apply))
    actions.extend(
        _prune_children(cfg.state_dir / "checkpoints", bucket="checkpoints", keep_last=keep_checkpoints, apply=apply, only_glob="*.json")
    )
    actions.extend(_prune_children(cfg.state_dir / "shares", bucket="shares", keep_last=keep_shares, apply=apply))
    if purge_replays:
        actions.extend(_prune_children(cfg.state_dir / "replays", bucket="replays", keep_last=0, apply=apply))
    actions.extend(
        _prune_children(cfg.state_dir / "tune_runs", bucket="tune_runs", keep_last=keep_tune_runs, apply=apply)
    )
    actions.extend(
        _prune_children(
            cfg.state_dir / "tune_workspaces",
            bucket="tune_workspaces",
            keep_last=keep_tune_workspaces,
            apply=apply,
        )
    )
    actions.extend(
        _prune_children(cfg.state_dir / "evidence", bucket="evidence", keep_last=keep_evidence, apply=apply)
    )

    hist_action: dict[str, Any] | None = None
    hist_stats = hs.compute_stats(cfg)
    if int(hist_stats.get("total_events") or 0) > keep_history:
        before_bytes = hs.events_path(cfg).stat().st_size if hs.events_path(cfg).is_file() else 0
        hres = hs.clear_events(cfg, keep_last=keep_history, apply=apply)
        after_bytes = hs.events_path(cfg).stat().st_size if hs.events_path(cfg).is_file() else before_bytes
        # Preview must estimate the same bytes a subsequent --apply would free;
        # reading the file back gives no delta when nothing was written.
        saved_bytes = (
            max(0, before_bytes - after_bytes) if apply
            else int(hres.get("removed_bytes") or 0)
        )
        hist_action = {
            "bucket": "history",
            "path": hres["history_file"],
            "removed_events": hres["removed_count"],
            "bytes": saved_bytes,
            "removed": bool(apply),
        }
        actions.append(hist_action)

    reclaimed_bytes = sum(int(a.get("bytes") or 0) for a in actions)
    verb = "已清理" if apply else "预览清理"
    return CommandResult(
        data={
            "state_dir": str(cfg.state_dir),
            "applied": bool(apply),
            "effect_tier": "applied_to_disk" if apply else "previewed",
            "scope_states": {"local": "verified" if apply else "unchanged"},
            "persisted_to_disk": bool(apply),
            "items_count": len(actions),
            "reclaimed_bytes": reclaimed_bytes,
            "reclaimed_mb": round(reclaimed_bytes / (1024 * 1024), 3),
            "actions": actions,
        },
        text=f"{verb} .state: {len(actions)} 项待回收 ({round(reclaimed_bytes / (1024 * 1024), 3)} MB)",
    )
