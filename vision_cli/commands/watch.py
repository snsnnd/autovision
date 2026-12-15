"""Parser registration for the external-change sentinel (`watch`)."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from . import CommandContext


def _domain():
    """Import the light watch domain lazily so ``--help`` stays fast."""
    from ..domains import watch as watch_dom

    return watch_dom


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    watch_p = sub.add_parser(
        "watch",
        parents=[common],
        help="外部工程变更哨兵：监视 XML 与伴生脚本并记录 external.change 事件",
    )
    watch_sub = watch_p.add_subparsers(dest="action", required=True)

    p = watch_sub.add_parser(
        "status",
        parents=[common],
        help="只读查看外部工程变更哨兵的 baseline 与最近事件（不写盘）",
    )
    p.add_argument("project", help="工程名或 XML 路径")
    p.add_argument("--ext", help="监视扩展名（逗号分隔，默认 .xml,.c，可加 .h）")
    p.add_argument("--recent", type=int, default=10, help="返回最近 N 条 external.change 摘要")
    p.set_defaults(op="watch.status", handler=lambda a: _domain().watch_status(
        ctx.cfg(a),
        project=a.project,
        extensions=a.ext,
        recent_limit=a.recent,
    ))

    p = watch_sub.add_parser(
        "scan",
        parents=[common],
        help="执行一次外部变更扫描并写出 before/after 快照、diff 与 external.change 事件（mutating）",
    )
    p.add_argument("project", help="工程名或 XML 路径")
    p.add_argument("--ext", help="监视扩展名（逗号分隔，默认 .xml,.c，可加 .h）")
    p.add_argument("--grace-seconds", type=float, default=5.0, help="vcli 写入宽限期（秒，0 表示禁用）")
    p.set_defaults(op="watch.scan", handler=lambda a: _domain().watch_scan(
        ctx.cfg(a),
        project=a.project,
        extensions=a.ext,
        grace_seconds=a.grace_seconds,
    ))

    p = watch_sub.add_parser(
        "run",
        parents=[common],
        help="前台循环监视工程变化，供 daemon/Runner 托管；支持 --once/--max-scans，Ctrl-C 优雅退出",
    )
    p.add_argument("project", help="工程名或 XML 路径")
    p.add_argument("--interval", type=float, default=2.0, help="扫描间隔秒数（默认 2）")
    p.add_argument("--once", action="store_true", help="只扫描一次后退出")
    p.add_argument("--max-scans", type=int, default=None, help="最多扫描 N 次后退出")
    p.add_argument("--ext", help="监视扩展名（逗号分隔，默认 .xml,.c，可加 .h）")
    p.add_argument("--grace-seconds", type=float, default=5.0, help="vcli 写入宽限期（秒，0 表示禁用）")

    def _run_handler(a: argparse.Namespace) -> Any:
        as_json = bool(getattr(a, "json", False) or getattr(a, "min_json", False))
        progress = None
        if not as_json:
            def progress(line: str) -> None:
                print(line, file=sys.stderr, flush=True)
        return _domain().watch_run(
            ctx.cfg(a),
            project=a.project,
            interval=a.interval,
            once=a.once,
            max_scans=a.max_scans,
            extensions=a.ext,
            grace_seconds=a.grace_seconds,
            progress=progress,
        )

    p.set_defaults(op="watch.run", handler=_run_handler)
