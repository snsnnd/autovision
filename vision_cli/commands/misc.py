"""Parser registration for misc commands (split from cli.build_parser)."""

from __future__ import annotations

import argparse

from . import CommandContext


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    hist_dom = ctx.domain("history")
    memo_dom = ctx.domain("memo")
    state_dom = ctx.domain("state")

    # history (CLI audit journal & self-analytics)
    hist_p = sub.add_parser("history", parents=[common], help="查看、检索与统计 CLI 自身使用记录与变更审计流")
    hist_sub = hist_p.add_subparsers(dest="action", required=True)

    p = hist_sub.add_parser("list", parents=[common], help="按时间倒序列出最近 CLI 调用与变更记录")
    p.add_argument("--project", help="按目标工程名过滤")
    p.add_argument("--op", dest="op_filter", metavar="OP", help="按操作名关键词过滤（如 attr.set / blueprint）")
    p.add_argument("--trace", dest="trace_id", help="按 flow trace_id 过滤")
    p.add_argument("--mutating-only", action="store_true", help="仅看实际发生落盘/写参/状态变更的记录")
    p.add_argument("--errors-only", action="store_true", help="仅看失败记录")
    p.add_argument("--since-hours", type=float, help="仅看最近 N 小时内记录")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(op="history.list", handler=lambda a: hist_dom.history_list(
        ctx.cfg(a),
        project=a.project,
        op=a.op_filter,
        trace_id=a.trace_id,
        mutating_only=a.mutating_only,
        errors_only=a.errors_only,
        since_hours=a.since_hours,
        limit=a.limit,
    ))

    p = hist_sub.add_parser("show", parents=[common], help="查看单条 event_id 详情或整条 flow trace_id 时间线")
    p.add_argument("identifier", help="evt_... 或 tr_...")
    p.set_defaults(op="history.show", handler=lambda a: hist_dom.history_show(ctx.cfg(a), a.identifier))

    p = hist_sub.add_parser("stats", parents=[common], help="统计 CLI 频次、错误率、耗时与输出字节画像")
    p.add_argument("--since-hours", type=float, help="仅统计最近 N 小时")
    p.add_argument("--top", type=int, default=10)
    p.add_argument("--all-operations", dest="all_operations", action="store_true",
                   help="返回全部 operations[]（默认只返回 top_ops，降低输出体积）")
    p.set_defaults(op="history.stats", handler=lambda a: hist_dom.history_stats(
        ctx.cfg(a), since_hours=a.since_hours, top=a.top,
        include_operations=getattr(a, "all_operations", False),
    ))

    p = hist_sub.add_parser("clear", parents=[common], help="按保留数量清理旧使用记录（默认预览，加 --apply 生效）")
    p.add_argument("--keep-last", type=int, default=0, help="保留最近 N 条（默认 0 清空）")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="history.clear", handler=lambda a: hist_dom.history_clear(
        ctx.cfg(a), keep_last=a.keep_last, apply=a.apply
    ))
    # memo (persistent semantic experience notes & pitfalls)
    memo_p = sub.add_parser("memo", parents=[common], help="语义级经验笔记与踩坑备忘录（与项目分享/onboard 联动）")
    memo_sub = memo_p.add_subparsers(dest="action", required=True)

    p = memo_sub.add_parser("set", parents=[common], help="记录或更新一条经验笔记（支持宏观/中观/微观分层 scope，传 --key 时幂等覆盖）")
    p.add_argument("--project", help="关联工程名（省略则为全局经验笔记）")
    p.add_argument("--tag", default="tip", choices=["warning", "param", "hardware", "tip", "todo", "decision"])
    p.add_argument("--scope", choices=["global", "project", "structure", "comp", "script", "attr", "macro", "meso", "micro", "tool", "param"],
                   help="分层透出视角: project/macro=看工程时出现, structure/meso=改结构连线时出现, comp|script|attr/micro=调具体组件脚本参数时出现")
    p.add_argument("--target", help="微观绑定对象名（如 图像检测器-3、u203.c 或 二值阈值）")
    p.add_argument("--trigger-ops", dest="trigger_ops", help="自定义触发该笔记显示的命令列表/通配符（逗号分隔，如 attr.set,tool.*,host.eval）")
    p.add_argument("--key", help="可选：同工程内唯一语义键，便于后续更新覆盖")
    p.add_argument("--id", dest="memo_id", help="可选：按 memo_id 直接更新")
    p.add_argument("--pin", action="store_true", help="置顶显示在 onboard 与交接简报顶部")
    p.add_argument("--author", default="user")
    p.add_argument("--text", required=True, help="经验内容（传 - 从 stdin 读取多行文本）")
    p.set_defaults(op="memo.set", handler=lambda a: memo_dom.memo_set(
        ctx.cfg(a),
        text=a.text,
        project=a.project,
        tag=a.tag,
        scope=a.scope,
        target=a.target,
        trigger_ops=[x.strip() for x in a.trigger_ops.split(",") if x.strip()] if a.trigger_ops else None,
        key=a.key,
        pinned=a.pin,
        author=a.author,
        memo_id=a.memo_id,
    ))

    p = memo_sub.add_parser("list", parents=[common], help="检索经验笔记（默认同时包含置顶全局笔记）")
    p.add_argument("--project", help="按工程名过滤")
    p.add_argument("--tag", choices=["warning", "param", "hardware", "tip", "todo", "decision"])
    p.add_argument("--scope", choices=["global", "project", "structure", "comp", "script", "attr", "macro", "meso", "micro", "tool", "param"])
    p.add_argument("--search", help="按文本/键关键词过滤")
    p.add_argument("--pinned-only", action="store_true")
    p.add_argument("--no-global", action="store_true", help="传入 --project 时不含全局笔记")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(op="memo.list", handler=lambda a: memo_dom.memo_list(
        ctx.cfg(a),
        project=a.project,
        tag=a.tag,
        scope=a.scope,
        search=a.search,
        pinned_only=a.pinned_only,
        no_global=a.no_global,
        limit=a.limit,
    ))

    p = memo_sub.add_parser("show", parents=[common], help="查看单条经验笔记详情")
    p.add_argument("identifier", help="memo_id 或 key")
    p.add_argument("--project")
    p.set_defaults(op="memo.show", handler=lambda a: memo_dom.memo_show(ctx.cfg(a), a.identifier, project=a.project))

    p = memo_sub.add_parser("del", parents=[common], help="删除一条经验笔记（默认预览，加 --apply 生效）")
    p.add_argument("identifier", help="memo_id 或 key")
    p.add_argument("--project")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="memo.del", handler=lambda a: memo_dom.memo_del(
        ctx.cfg(a), a.identifier, project=a.project, apply=a.apply
    ))

    p = memo_sub.add_parser("triggers-show", parents=[common], help="查看默认及自定义的宏观/中观/微观 memo 自动透出触发规则")
    p.add_argument("--project", help="按工程名查看（同时合并全局自定义规则）")
    p.set_defaults(op="memo.triggers_show", handler=lambda a: memo_dom.memo_triggers_show(
        ctx.cfg(a), project=a.project
    ))

    p = memo_sub.add_parser("triggers-set", parents=[common], help="自定义各分层 memo 自动提示触发命令（默认预览，加 --apply 生效）")
    p.add_argument("--project", help="可选：仅针对指定工程配置覆盖（省略则为全局配置）")
    p.add_argument("--macro", help="宏观层触发命令（逗号分隔，传空串禁用，支持通配符）")
    p.add_argument("--meso", help="中观结构层触发命令（逗号分隔，传空串禁用，支持通配符）")
    p.add_argument("--micro", help="微观调参层触发命令（逗号分隔，传空串禁用，支持通配符）")
    p.add_argument("--spec", dest="spec_json", help="完整 JSON 触发配置（路径 / - / 内联）")
    p.add_argument("--reset", action="store_true", help="重置为出厂默认触发器")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="memo.triggers_set", handler=lambda a: memo_dom.memo_triggers_set(
        ctx.cfg(a), project=a.project, macro=a.macro, meso=a.meso,
        micro=a.micro, spec_json=a.spec_json, reset=a.reset, apply=a.apply
    ))
    # state (.state disk health inspection & retention garbage collection)
    st_p = sub.add_parser("state", parents=[common], help="查看 `.state` 各状态域磁盘占用并安全回收过期备份/缓存")
    st_sub = st_p.add_subparsers(dest="action", required=True)

    p = st_sub.add_parser("status", parents=[common], help="汇总 `.state` 各目录文件数与体积占用")
    p.set_defaults(op="state.status", handler=lambda a: state_dom.state_status(ctx.cfg(a)))

    p = st_sub.add_parser("gc", parents=[common], help="按保留策略回收过期 backups/checkpoints/shares/history/tune_runs/tune_workspaces/evidence（默认预览，不删 memos/flows/pin样本）")
    p.add_argument("--keep-backups", type=int, default=10)
    p.add_argument("--keep-checkpoints", type=int, default=20)
    p.add_argument("--keep-shares", type=int, default=5)
    p.add_argument("--keep-history", type=int, default=500)
    p.add_argument("--keep-tune-runs", type=int, default=20, help="保留 `.state/tune_runs/` 最近 N 个调参运行（默认 20）")
    p.add_argument("--keep-tune-workspaces", type=int, default=3, help="保留 `.state/tune_workspaces/` 最近 N 个隔离调参工作区（默认 3）")
    p.add_argument("--keep-evidence", type=int, default=50, help="保留 `.state/evidence/` 最近 N 个失败证据包（默认 50）")
    p.add_argument("--purge-replays", action="store_true", help="同时清理 `.state/replays/` 临时回放工程")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="state.gc", handler=lambda a: state_dom.state_gc(
        ctx.cfg(a),
        keep_backups=a.keep_backups,
        keep_checkpoints=a.keep_checkpoints,
        keep_shares=a.keep_shares,
        keep_history=a.keep_history,
        keep_tune_runs=a.keep_tune_runs,
        keep_tune_workspaces=a.keep_tune_workspaces,
        keep_evidence=a.keep_evidence,
        purge_replays=a.purge_replays,
        apply=a.apply,
    ))
