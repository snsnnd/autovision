"""External-change sentinel commands (`watch status|scan|run`).

The domain is intentionally thin: all scanning/state work lives in
:mod:`vision_cli.change_sentinel`.  These handlers are suitable for a
daemon/Runner-hosted foreground process.
"""

from __future__ import annotations

from typing import Any, Callable

from .. import change_sentinel as sentinel
from ..config import RuntimeConfig
from ..envelope import CommandResult


def _extensions(raw: str | None):
    return None if raw in (None, "") else sentinel.normalize_extensions(raw)


def watch_status(
    cfg: RuntimeConfig,
    *,
    project: str,
    extensions: str | None = None,
    recent_limit: int = 10,
) -> CommandResult:
    """Inspect the accepted baseline and recent external-change events (read-only)."""
    data = sentinel.watch_status(
        cfg,
        project,
        extensions=_extensions(extensions),
        recent_limit=recent_limit,
    )
    lines = [
        f"watch {data['project']}: initialized={data['initialized']} "
        f"files={data['file_count']} baseline={data['baseline_file_count']} "
        f"pending_expected={data['pending_expected_count']}",
        f"  project_file={data['project_file']}",
        f"  watch_dir={data['watch_dir']}",
        f"  last_scan={data.get('last_scan') or '-'} last_event={data.get('last_event_id') or '-'}",
        f"  recent_external_events={len(data.get('recent_events') or [])}",
    ]
    for row in data.get("recent_events") or []:
        lines.append(
            f"  - {row.get('ts')} {row.get('event_id')} files={len(row.get('changed_files') or [])} "
            f"params={row.get('parameter_diff_count', 0)} snapshot={row.get('snapshot_dir') or '-'}"
        )
    return CommandResult(data=data, text="\n".join(lines))


def watch_scan(
    cfg: RuntimeConfig,
    *,
    project: str,
    extensions: str | None = None,
    grace_seconds: float = sentinel.DEFAULT_GRACE_SECONDS,
) -> CommandResult:
    """Run one scan and write snapshots/events/baseline (mutating, no --apply)."""
    data = sentinel.scan_once(
        cfg,
        project,
        extensions=_extensions(extensions),
        grace_seconds=grace_seconds,
    )
    if data.get("initialized_baseline"):
        text = (
            f"watch {data['project']}: baseline 已初始化 "
            f"({len(data.get('files') or {})} 个文件) -> {data['baseline_dir']}"
        )
    elif data.get("event_id"):
        text = (
            f"watch {data['project']}: 检测到 {data['changed_count']} 个外部变更 "
            f"files={', '.join(data.get('changed_files') or [])} "
            f"event={data['event_id']} snapshot={data.get('snapshot_dir')}"
        )
    elif data.get("detected_count"):
        suppressed = ", ".join(
            f"{row.get('path')}({row.get('reason')})" for row in data.get("suppressed") or []
        )
        text = (
            f"watch {data['project']}: 检测到 {data['detected_count']} 个变化但已静默接受 "
            f"[{suppressed}]"
        )
    else:
        text = f"watch {data['project']}: 无变化"
    warnings = data.get("warnings") or []
    if warnings:
        text += "\n警告: " + "; ".join(warnings)
    return CommandResult(data=data, text=text)


def watch_run(
    cfg: RuntimeConfig,
    *,
    project: str,
    interval: float = 2.0,
    once: bool = False,
    max_scans: int | None = None,
    extensions: str | None = None,
    grace_seconds: float = sentinel.DEFAULT_GRACE_SECONDS,
    stop_event: Any = None,
    progress: Callable[[str], None] | None = None,
) -> CommandResult:
    """Run the foreground watch loop until Ctrl-C / max scans / stop event."""
    def _on_scan(result: dict[str, Any]) -> None:
        if progress is None:
            return
        if result.get("initialized_baseline"):
            progress(f"watch {result['project']}: baseline 已初始化")
        elif result.get("event_id"):
            progress(
                f"watch {result['project']}: external.change {result['changed_count']} 个文件 "
                f"event={result['event_id']}"
            )
        elif result.get("detected_count"):
            progress(
                f"watch {result['project']}: {result['detected_count']} 个变化已静默接受"
            )
        else:
            progress(f"watch {result['project']}: 无变化")

    data = sentinel.run_watch(
        cfg,
        project,
        interval=interval,
        once=once,
        max_scans=max_scans,
        extensions=_extensions(extensions),
        grace_seconds=grace_seconds,
        stop_event=stop_event,
        on_scan=_on_scan,
    )
    text = (
        f"watch run 结束 [{data['project']}]: scans={data['scan_count']} "
        f"stopped_by={data['stopped_by']} external_events={len(data.get('event_ids') or [])}"
    )
    return CommandResult(data=data, text=text)
