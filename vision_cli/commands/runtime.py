"""Parser registration for runtime commands (split from cli.build_parser)."""

from __future__ import annotations

import argparse

from . import CommandContext


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    rt_dom = ctx.domain("runtime")
    diag_dom = ctx.domain("diagnose")

    # attr
    attr_p = sub.add_parser("attr", parents=[common], help="在线 WebApi 组件属性读写")
    attr_sub = attr_p.add_subparsers(dest="action", required=True)
    p = attr_sub.add_parser("list", parents=[common], help="列出在线组件")
    p.add_argument("--url")
    p.set_defaults(op="attr.list", handler=lambda a: rt_dom.attr_list(ctx.cfg(a), url=a.url))

    p = attr_sub.add_parser("info", parents=[common], help="读取在线组件属性 schema")
    p.add_argument("comp")
    p.add_argument("--compact", action="store_true", help="精简返回（忽略重名冲突并省略空 range/describe）")
    p.add_argument("--outputs-only", dest="outputs_only", action="store_true",
                   help="仅返回 output 标记属性（native 提供该元数据；HTTP 缺少时报错而非猜测）")
    p.add_argument("--changed-only", dest="changed_only", action="store_true",
                   help="仅保留非默认/变更输入与输出属性（配合 XML/模板基线对比，极省 Token）")
    p.add_argument("--project", help="配合 --changed-only 指定对比基线工程")
    p.add_argument("--url")
    p.set_defaults(op="attr.info", handler=lambda a: rt_dom.attr_info(
        ctx.cfg(a), a.comp, compact=a.compact,
        outputs_only=bool(getattr(a, "outputs_only", False)),
        changed_only=bool(getattr(a, "changed_only", False)),
        project=getattr(a, "project", None),
        url=a.url,
    ))

    p = attr_sub.add_parser("get", parents=[common], help="读取在线属性值")
    p.add_argument("keys", nargs="+")
    p.add_argument("--partial", "--best-effort", dest="partial", action="store_true",
                   help="遇到缺失属性 HTTP 404 时二分定位缺失项并返回其余有效值")
    p.add_argument("--compact", action="store_true", help="精简错误字段输出")
    p.add_argument("--url")
    p.set_defaults(op="attr.get", handler=lambda a: rt_dom.attr_get(
        ctx.cfg(a), a.keys, partial=a.partial, compact=a.compact, url=a.url
    ))

    p = attr_sub.add_parser("sample", parents=[common], help="连续采样多个不同处理帧的运行时属性（优先 --shm 原子零撕裂，或回退计数/轮询）")
    p.add_argument("keys", nargs="*", help="待采样属性（非 --shm 模式必填 组件.属性；--shm 模式可省略以全量采样）")
    p.add_argument("--frames", type=int, default=10, help="保留采样帧数（默认 10）")
    p.add_argument("--warmup-frames", type=int, default=0, help="先观察但不计入统计的启动帧数")
    p.add_argument("--shm", help="Win32 SPSC 原子共享内存环名（传 auto 需配合 --project 自动发现；atomic=true, sync_status=exact）")
    p.add_argument("--project", help="可选：配合 --shm auto 或自动探活工程已挂载的 atomic-shm 共享内存环")
    p.add_argument("--sync-comp", help="计数同步组件")
    p.add_argument("--sync-attr", help="自定义计数同步属性")
    p.add_argument("--sync-counter", help="完整同步计数属性，格式为 组件.属性")
    p.add_argument("--interval", type=float, default=0.25)
    p.add_argument("--timeout", type=float, default=25.0)
    p.add_argument("--strict-missing", dest="strict_missing", action="store_true", help="禁用部分缺失降级")
    p.add_argument("--compact", action="store_true", help="仅返回汇总统计（省略逐帧列表）")
    p.add_argument("--save-report", dest="save_report", help="将完整逐帧采样明细落盘到 JSON 文件")
    p.add_argument("--save-csv", dest="save_csv", help="将保留帧明细落盘到 CSV 文件")
    p.add_argument("--report-dir", dest="report_dir", help="按同一时间戳同时生成 JSON 和 CSV")
    p.add_argument("--url")
    p.set_defaults(op="attr.sample", handler=lambda a: rt_dom.attr_sample(
        ctx.cfg(a), a.keys, frames=a.frames, sync_comp=a.sync_comp, sync_attr=a.sync_attr,
        sync_counter=a.sync_counter, interval=a.interval, timeout=a.timeout, warmup_frames=a.warmup_frames,
        partial=not a.strict_missing, compact=a.compact, save_report=a.save_report,
        save_csv=a.save_csv, report_dir=a.report_dir, shm=a.shm, project=a.project, url=a.url
    ))

    p = attr_sub.add_parser("set", parents=[common], help="写入在线属性并读回校验")
    p.add_argument("pairs", nargs="+")
    p.add_argument("--strict", action="store_true", help="严格预检 + 默认创建回滚检查点并在写入失败时自动回滚")
    p.add_argument("--persist", action="store_true", help="将已校验的在线修改记入持久化计划，在 host stop 时自动写回 XML")
    p.add_argument("--project", help="配合 --persist 指定工程名（默认自动查询宿主）")
    p.add_argument("--checkpoint", action="store_true", help="写入前创建参数检查点（仅非 strict 模式需要显式开启）")
    p.add_argument("--no-checkpoint", dest="no_checkpoint", action="store_true",
                   help="即使 --strict 也不创建检查点、不自动回滚")
    p.add_argument("--rollback-on-failure", dest="rollback_on_failure", action="store_true",
                   help="写入失败时从本次检查点回滚（--strict 默认开启）")
    p.add_argument("--verify", action="append", default=None, metavar="组件.属性=期望值",
                   help="写入后回读校验指定属性（可重复）")
    p.add_argument("--verify-frames", dest="verify_frames", type=int, default=1,
                   help="postflight 回读帧数（默认 1）")
    p.add_argument("--rollback-on-postflight-failure", dest="rollback_on_postflight_failure",
                   action="store_true", help="postflight 校验失败时从检查点回滚")
    p.add_argument("--url")
    p.set_defaults(op="attr.set", handler=lambda a: rt_dom.attr_set(
        ctx.cfg(a), a.pairs, strict=a.strict, persist=a.persist, project=a.project, url=a.url,
        checkpoint=(
            a.strict
            or a.checkpoint
            or a.rollback_on_failure
            or a.rollback_on_postflight_failure
        ) and not a.no_checkpoint,
        rollback_on_failure=(a.strict and not a.no_checkpoint) or a.rollback_on_failure,
        verify=a.verify,
        verify_frames=a.verify_frames,
        rollback_on_postflight_failure=a.rollback_on_postflight_failure and not a.no_checkpoint,
    ))

    p = attr_sub.add_parser("cmd", parents=[common], help="调用 WebApi execute-cmd-json 并自动二次解包响应 JSON")
    p.add_argument("cmd_json", help="JSON 指令字符串（传 - 从 stdin 读取）")
    p.add_argument("--url")
    p.set_defaults(op="attr.cmd", handler=lambda a: rt_dom.attr_cmd(ctx.cfg(a), a.cmd_json, url=a.url))

    p = attr_sub.add_parser("checkpoint", parents=[common], help="调参前保存组件在线属性快照，支持后续一键回滚")
    p.add_argument("targets", nargs="+", help="组件名或 组件.属性 键")
    p.add_argument("--name", help="检查点标签")
    p.add_argument("--project", help="关联工程名")
    p.add_argument("--url")
    p.set_defaults(op="attr.checkpoint", handler=lambda a: rt_dom.attr_checkpoint(
        ctx.cfg(a), a.targets, name=a.name, project=a.project, url=a.url
    ))

    p = attr_sub.add_parser("rollback", parents=[common], help="从在线参数检查点一键写回恢复并严格校验")
    p.add_argument("checkpoint", help="checkpoint_id 或检查点 JSON 文件路径")
    p.add_argument("--no-strict", dest="no_strict", action="store_true")
    p.add_argument("--url")
    p.set_defaults(op="attr.rollback", handler=lambda a: rt_dom.attr_rollback(
        ctx.cfg(a), a.checkpoint, strict=not a.no_strict, url=a.url
    ))

    p = attr_sub.add_parser("checkpoint-list", parents=[common], help="列出已保存的在线参数检查点")
    p.add_argument("--project", help="按工程名过滤")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(op="attr.checkpoint_list", handler=lambda a: rt_dom.attr_checkpoint_list(
        ctx.cfg(a), project=a.project, limit=a.limit
    ))

    p = attr_sub.add_parser("checkpoint-del", parents=[common], help="删除指定检查点或按 --keep-last 保留最近 N 个（默认预览）")
    p.add_argument("checkpoint", nargs="?", help="checkpoint_id 或路径（与 --keep-last 二选一）")
    p.add_argument("--keep-last", type=int, help="保留最近 N 个检查点，清理更早文件")
    p.add_argument("--project", help="配合 --keep-last 按工程过滤")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="attr.checkpoint_del", handler=lambda a: rt_dom.attr_checkpoint_del(
        ctx.cfg(a), a.checkpoint, keep_last=a.keep_last, project=a.project, apply=a.apply
    ))
    # snap
    p = sub.add_parser("snap", parents=[common], help="同步采图与指标快照")
    p.add_argument("comp", nargs="?")
    p.add_argument("--comp", dest="comp_flag", help="目标组件名（--comp 与位置参数二选一）")
    p.add_argument("--attrs", help="逗号分隔属性名")
    p.add_argument("--image", help="指定图像属性名")
    p.add_argument("--out", help="图像输出路径")
    p.add_argument("--png", action="store_true")
    p.add_argument("--wait", type=float, default=0.0)
    p.add_argument("--sync-comp", help="计数同步组件")
    p.add_argument("--crop", help="可选裁剪区域 x1,y1,x2,y2（节省多模态识图 Token）")
    p.add_argument("--scale", type=float, help="可选等比缩放系数（如 0.5）")
    p.add_argument("--compact", action="store_true", help="精简 frame_identity 冗余采样时间戳字段")
    p.add_argument("--full-shape", dest="full_shape", action="store_true",
                   help="原生取图时输出完整 shape 点集（默认仅摘要，避免 Token 膨胀）")
    p.add_argument("--shape-only", dest="shape_only", action="store_true",
                   help="仅通过原生内核提取 shape 矢量摘要与属性，不导出图片像素（极省 Token）")
    p.add_argument("--shm", help="直接从 Win32 SPSC 共享内存环零竞态读取最新原子帧+属性（tier=native_atomic；支持 auto 配合 --project）")
    p.add_argument("--project", help="配合 --shm auto 或无组件名时自动探测工程已挂载的 atomic-shm 共享内存环")
    p.add_argument("--url")
    p.set_defaults(op="snap", handler=lambda a: ctx.snap(ctx.cfg(a), a))
    # diagnose
    p = sub.add_parser("diagnose", parents=[common], help="四段式工程健康检查、监控探测与日志故障定位")
    p.add_argument("project")
    p.add_argument("--live", action="store_true", help="实时探测在线 WebApi 监控指标")
    p.add_argument("--tail", type=int, default=40, help="提取最近错误日志行数")
    p.add_argument("--compact", action="store_true", help="省略大段监控配置/绑定规则元数据")
    p.add_argument("--errors-only", dest="errors_only", action="store_true", help="仅保留异常节点与日志错误详情（绿灯时极简返回）")
    p.add_argument("--url")
    p.set_defaults(op="diagnose", handler=lambda a: diag_dom.diagnose_project(
        ctx.cfg(a), a.project, live=a.live, log_tail=a.tail,
        compact=a.compact, errors_only=a.errors_only, url=a.url
    ))
