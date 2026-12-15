"""CLI history inspection, analytics, and cleanup commands (`history`)."""

from __future__ import annotations

from .. import history_store as hs
from ..config import RuntimeConfig
from ..envelope import CommandResult


def history_list(
    cfg: RuntimeConfig,
    *,
    project: str | None = None,
    op: str | None = None,
    trace_id: str | None = None,
    mutating_only: bool = False,
    errors_only: bool = False,
    since_hours: float | None = None,
    limit: int = 20,
) -> CommandResult:
    """List recent CLI audit events in reverse chronological order."""
    rows = hs.query_events(
        cfg,
        project=project,
        op=op,
        trace_id=trace_id,
        mutating_only=mutating_only,
        errors_only=errors_only,
        since_hours=since_hours,
        limit=limit,
    )
    lines = [
        f"{r.get('ts', '-')} {r.get('event_id', '-')} [{'OK' if r.get('ok') else 'ERR'}"
        f"{'*' if r.get('mutating') else ''}] {r.get('op', '-')} "
        f"proj={r.get('project') or '-'} {r.get('duration_ms', 0)}ms"
        for r in rows
    ]
    return CommandResult(
        data={
            "history_file": str(hs.events_path(cfg)),
            "count": len(rows),
            "events": rows,
        },
        text="\n".join(lines) or "(暂无 CLI 使用记录)",
    )


def history_show(cfg: RuntimeConfig, identifier: str) -> CommandResult:
    """Inspect a single CLI event or all events belonging to a flow `trace_id`."""
    res = hs.find_event_or_trace(cfg, identifier)
    if res["kind"] == "trace":
        evs = res["events"]
        lines = [f"Trace {res['trace_id']} ({res['count']} 条记录):"]
        for e in evs:
            lines.append(
                f"  - {e.get('event_id')} [{e.get('dispatch')}] {e.get('op')} "
                f"ok={e.get('ok')} ({e.get('duration_ms')}ms)"
            )
    else:
        e = res["event"]
        lines = [
            f"Event {e.get('event_id')}: op={e.get('op')} ok={e.get('ok')} mutating={e.get('mutating')}",
            f"  ts={e.get('ts')} dispatch={e.get('dispatch')} project={e.get('project') or '-'}",
            f"  argv={' '.join(e.get('argv') or [])}",
        ]
        if e.get("error"):
            lines.append(f"  error={e['error']}")
    return CommandResult(data=res, text="\n".join(lines))


def history_stats(
    cfg: RuntimeConfig,
    *,
    since_hours: float | None = None,
    top: int = 10,
    include_operations: bool = False,
) -> CommandResult:
    """Summarize CLI usage frequencies, failure rates, latency, and output bytes.

    The full per-operation list is opt-in (``--all-operations``) to keep the
    default response small; ``top_ops`` always carries the top N metrics.
    """
    stats = hs.compute_stats(cfg, since_hours=since_hours, top_n=top)
    if not include_operations:
        stats.pop("operations", None)
    lines = [
        f"CLI 使用统计: total={stats['total_events']} ok={stats['ok_count']} "
        f"err={stats['error_count']} mutating={stats['mutating_count']} "
        f"bytes={stats['total_output_bytes']}",
    ]
    for row in stats["top_ops"]:
        lines.append(
            f"  {row['op']:24s} n={row['count']:4d} err={row['errors']:3d} "
            f"mut={row['mutating']:3d} avg={row['avg_ms']:7.1f}ms "
            f"p95={row['p95_ms']:7.1f}ms bytes={row['total_bytes']} "
            f"p95_bytes={row['p95_bytes']:.0f}"
        )
    return CommandResult(data=stats, text="\n".join(lines))


def history_clear(cfg: RuntimeConfig, *, keep_last: int = 0, apply: bool = False) -> CommandResult:
    """Clear or trim CLI usage journal (preview by default, --apply to persist)."""
    res = hs.clear_events(cfg, keep_last=keep_last, apply=apply)
    action = "已清理" if res["applied"] else "预览清理"
    text = f"{action} CLI 历史记录: {res['before_count']} -> {res['after_count']} 条"
    return CommandResult(data=res, text=text)
