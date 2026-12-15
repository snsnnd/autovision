"""Parser registration for project commands (split from cli.build_parser)."""

from __future__ import annotations

import argparse

from . import CommandContext


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    proj_dom = ctx.domain("project")
    comp_dom = ctx.domain("comp")
    tool_dom = ctx.domain("tool")
    route_dom = ctx.domain("route")

    # project
    proj_p = sub.add_parser("project", parents=[common], help="工程级离线操作与校验")
    proj_sub = proj_p.add_subparsers(dest="action", required=True)
    p = proj_sub.add_parser("list", parents=[common], help="列出所有工程及校验状态")
    p.set_defaults(op="project.list", handler=lambda a: proj_dom.project_list(ctx.cfg(a)))

    p = proj_sub.add_parser("new", parents=[common], help="从零新建最小工程或从模板复制（默认纯原生内核，不再强制挂载 WebApi）")
    p.add_argument("name")
    p.add_argument("--from", dest="from_project", help="从已有工程复制")
    p.add_argument("--with-webapi", dest="with_webapi", action="store_true", help="兼容模式：显式附加 WebApi服务 组件")
    p.add_argument("--no-webapi", action="store_true", help="保留兼容参数（当前默认已不附加 WebApi服务）")
    p.add_argument("--with-camera", dest="with_camera", choices=["hik", "dahua", "generic"],
                   help="附加最小 通用相机组件 脚手架（hik/dahua 写入对应参数描述文件，generic 留空）")
    p.add_argument("--with-detector", dest="with_detector", action="store_true",
                   help="附加 图像检测器 + 斑点分析工具，并在有相机时自动建立槽位路由与连线")
    p.add_argument("--camera-name", dest="camera_name", default="",
                   help="可选：预填 通用相机组件.选择相机设备（默认留空，后续 cam configure 绑定）")
    p.add_argument("--port", type=int, default=8090)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.new", handler=lambda a: proj_dom.project_new(
        ctx.cfg(a), a.name, from_project=a.from_project,
        with_webapi=bool(getattr(a, "with_webapi", False)) and not bool(getattr(a, "no_webapi", False)),
        port=a.port,
        with_camera=getattr(a, "with_camera", None),
        with_detector=bool(getattr(a, "with_detector", False)),
        camera_name=getattr(a, "camera_name", ""),
        apply=a.apply
    ))

    p = proj_sub.add_parser("info", parents=[common], help="查看工程结构总览")
    p.add_argument("project")
    p.add_argument("--compact", action="store_true",
                   help="仅返回名称/库/画布/数量与校验摘要，省略全量 factories 与 routes")
    p.set_defaults(op="project.info", handler=lambda a: proj_dom.project_info(
        ctx.cfg(a), a.project, compact=bool(getattr(a, "compact", False))
    ))

    p = proj_sub.add_parser("validate", parents=[common], help="校验工程结构、连线一致性与可选外部资源")
    p.add_argument("project")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--strict-para", dest="strict_para", action="store_true",
                   help="将相机参数描述文件缺失/缺少必需键视为校验失败（默认仅警告）")
    p.add_argument("--with-resources", "--check-resources", dest="with_resources", action="store_true",
                   help="将缺失外部 DLL/图像目录等必需资源一并视为校验失败")
    p.set_defaults(op="project.validate", handler=lambda a: proj_dom.project_validate(
        ctx.cfg(a), a.project, strict=a.strict, with_resources=a.with_resources,
        strict_para=bool(getattr(a, "strict_para", False)),
    ))

    p = proj_sub.add_parser("acceptance", parents=[common], help="只读验收工程、工作区和可选运行时，不启动或停止宿主")
    p.add_argument("project")
    p.add_argument("--workspace", help="可选 Workspace 目录，执行清单文件完整性校验")
    p.add_argument("--live", action="store_true", help="只读探测当前宿主和 Native/WebAPI，不启动宿主")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--no-resources", dest="with_resources", action="store_false",
                   help="不将缺失工程资源作为验收失败")
    p.set_defaults(with_resources=True)
    p.set_defaults(op="project.acceptance", handler=lambda a: proj_dom.project_acceptance(
        ctx.cfg(a), a.project, workspace=a.workspace, live=a.live,
        strict=a.strict, with_resources=a.with_resources
    ))

    p = proj_sub.add_parser("resources", parents=[common], help="检查工程显式库与输入资源文件")
    p.add_argument("project")
    p.set_defaults(op="project.resources", handler=lambda a: proj_dom.project_resources(ctx.cfg(a), a.project))

    p = proj_sub.add_parser("sync", parents=[common], help="按 JSON 声明计划单事务搭建/修改工程")
    p.add_argument("project")
    p.add_argument("--plan", required=True, help="JSON 构建计划路径（传 - 从 stdin 读取）")
    p.add_argument("--verbose", action="store_true", help="展开完整 actions 操作明细（默认成功时仅返回计数摘要）")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.sync", handler=lambda a: proj_dom.project_sync(
        ctx.cfg(a), a.project, plan_file=a.plan, apply=a.apply, verbose=a.verbose
    ))

    p = proj_sub.add_parser("blueprint-apply", parents=[common], help="声明式工程蓝图编译（自动 DAG 排版+正交连线+校验，加 --apply 落盘）")
    p.add_argument("--spec", dest="spec_file", help="蓝图 JSON 文件路径（传 - 从 stdin 读取）")
    p.add_argument("--spec-json", dest="spec_json", help="直接传入蓝图 JSON 字符串（传 - 从 stdin 读取）")
    p.add_argument("--project", dest="project_override", help="可选：覆盖蓝图内 target project")
    p.add_argument("--overwrite", action="store_true", help="允许覆盖已有工程")
    p.add_argument("--verbose", action="store_true", help="展开完整 sync_actions / warnings 明细")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.blueprint_apply", handler=lambda a: proj_dom.project_blueprint_apply(
        ctx.cfg(a), spec_file=a.spec_file, spec_json=a.spec_json,
        project_override=a.project_override, overwrite=a.overwrite, apply=a.apply, verbose=a.verbose,
    ))

    p = proj_sub.add_parser("blueprint-export", parents=[common], help="将已有工程 XML 反译为声明式蓝图 JSON")
    p.add_argument("project")
    p.add_argument("--full", action="store_true", help="保留画布坐标/线拐点与默认属性")
    p.add_argument("--out", help="可选：保存蓝图 JSON 到指定文件路径")
    p.set_defaults(op="project.blueprint_export", handler=lambda a: proj_dom.project_blueprint_export(
        ctx.cfg(a), a.project, full=a.full, out=a.out
    ))

    p = proj_sub.add_parser("diff", parents=[common], help="语义对比两个工程（库/组件/工具/属性/链接/路由）")
    p.add_argument("project_a")
    p.add_argument("project_b")
    p.set_defaults(op="project.diff", handler=lambda a: proj_dom.project_diff(ctx.cfg(a), a.project_a, a.project_b))

    p = proj_sub.add_parser("backup", parents=[common], help="备份工程 XML 及指纹到 state/backups")
    p.add_argument("project")
    p.add_argument("--tag")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.backup", handler=lambda a: proj_dom.project_backup(ctx.cfg(a), a.project, tag=a.tag, apply=a.apply))

    p = proj_sub.add_parser("restore", parents=[common], help="从备份目录或 XML 恢复工程（自动先备份现有文件）")
    p.add_argument("project")
    p.add_argument("--from-backup", required=True, dest="from_backup")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.restore", handler=lambda a: proj_dom.project_restore(ctx.cfg(a), a.project, from_backup=a.from_backup, apply=a.apply))

    p = proj_sub.add_parser("rename", parents=[common], help="安全重命名工程 XML（含严格校验与原件备份）")
    p.add_argument("project")
    p.add_argument("new_name")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.rename", handler=lambda a: proj_dom.project_rename(ctx.cfg(a), a.project, a.new_name, apply=a.apply))

    p = proj_sub.add_parser("delete", parents=[common], help="安全删除工程 XML（删除前自动备份）")
    p.add_argument("project")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.delete", handler=lambda a: proj_dom.project_delete(ctx.cfg(a), a.project, apply=a.apply))

    p = proj_sub.add_parser("brief", parents=[common], help="生成本地工程交接与上手简报（融合拓扑/参数/经验笔记/最近历史）")
    p.add_argument("project")
    p.add_argument("--goal", help="可选：补充业务检测目标说明")
    p.add_argument("--out", help="可选：将 BRIEF.md 保存到指定路径")
    p.add_argument("--history-limit", type=int, default=10, help="附带最近 N 条历史变更轨迹")
    p.set_defaults(op="project.brief", handler=lambda a: proj_dom.project_brief(
        ctx.cfg(a), a.project, goal=a.goal, out=a.out, history_limit=a.history_limit
    ))

    p = proj_sub.add_parser("share", parents=[common], help="导出便携工程分享包（XML+伴生脚本/.mem+蓝图+经验笔记+历史+BRIEF.md）")
    p.add_argument("project")
    p.add_argument("--out", help="导出目录或 .zip 文件路径（默认写入 <state_dir>/shares/）")
    p.add_argument("--zip", dest="zip_output", action="store_true", help="同时生成 .zip 压缩包")
    p.add_argument("--goal", help="可选：写入 BRIEF.md 的业务目标说明")
    p.add_argument("--history-limit", type=int, default=15)
    p.set_defaults(op="project.share", handler=lambda a: proj_dom.project_share(
        ctx.cfg(a), a.project, out=a.out, zip_output=a.zip_output, goal=a.goal, history_limit=a.history_limit
    ))

    p = proj_sub.add_parser("share-import", parents=[common], help="校验并导入分享工程包（含伴生脚本/.mem与经验笔记，默认预览）")
    p.add_argument("source", help="分享包目录或 .zip 文件路径")
    p.add_argument("--as", dest="as_name", help="可选：导入后的新工程名")
    p.add_argument("--overwrite", action="store_true", help="允许覆盖目标已有同名工程（覆盖前自动备份）")
    p.add_argument("--no-memos", dest="no_memos", action="store_true", help="仅导入工程，跳过导入包内经验笔记")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.share_import", handler=lambda a: proj_dom.project_share_import(
        ctx.cfg(a), a.source, as_name=a.as_name, overwrite=a.overwrite, with_memos=not a.no_memos, apply=a.apply
    ))
    # comp
    comp_p = sub.add_parser("comp", parents=[common], help="顶层组件实例与属性操作")
    comp_sub = comp_p.add_subparsers(dest="action", required=True)
    p = comp_sub.add_parser("list", parents=[common], help="列出组件")
    p.add_argument("project")
    p.set_defaults(op="comp.list", handler=lambda a: comp_dom.comp_list(ctx.cfg(a), a.project))

    p = comp_sub.add_parser("info", parents=[common], help="查看组件全部属性与子槽位")
    p.add_argument("project")
    p.add_argument("comp")
    p.add_argument("--compact", action="store_true", help="省略默认空值与槽位展开，保留关键/脚本属性")
    p.set_defaults(op="comp.info", handler=lambda a: comp_dom.comp_info(ctx.cfg(a), a.project, a.comp, compact=a.compact))

    p = comp_sub.add_parser("add", parents=[common], help="新增组件实例")
    p.add_argument("project")
    p.add_argument("type")
    p.add_argument("--as", dest="as_name")
    p.add_argument("--from-project", dest="from_project")
    p.add_argument("--from", dest="from_instance")
    p.add_argument("--blank", action="store_true",
                   help="无供体工程时使用内置最小模板（通用相机组件/图像检测器/斑点分析工具）")
    p.add_argument("--no-canvas", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="comp.add", handler=lambda a: comp_dom.comp_add(
        ctx.cfg(a), a.project, a.type, as_name=a.as_name, from_project=a.from_project,
        from_instance=a.from_instance, canvas=(False if a.no_canvas else None),
        blank=bool(getattr(a, "blank", False)), apply=a.apply
    ))

    p = comp_sub.add_parser("del", parents=[common], help="删除组件实例")
    p.add_argument("project")
    p.add_argument("comp")
    p.add_argument("--force", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="comp.del", handler=lambda a: comp_dom.comp_del(ctx.cfg(a), a.project, a.comp, force=a.force, apply=a.apply))

    p = comp_sub.add_parser("move", parents=[common], help="修改组件画布坐标框")
    p.add_argument("project")
    p.add_argument("comp")
    p.add_argument("--x", type=int)
    p.add_argument("--y", type=int)
    p.add_argument("--w", type=int)
    p.add_argument("--h", type=int)
    p.add_argument("--rect")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="comp.move", handler=lambda a: comp_dom.comp_move(
        ctx.cfg(a), a.project, a.comp, x=a.x, y=a.y, w=a.w, h=a.h, rect=a.rect, apply=a.apply
    ))

    p = comp_sub.add_parser("get", parents=[common], help="读取离线组件属性值")
    p.add_argument("project")
    p.add_argument("key")
    p.set_defaults(op="comp.get", handler=lambda a: comp_dom.comp_get(ctx.cfg(a), a.project, a.key))

    p = comp_sub.add_parser("set", parents=[common], help="修改离线组件属性值")
    p.add_argument("project")
    p.add_argument("pairs", nargs="+")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="comp.set", handler=lambda a: comp_dom.comp_set(ctx.cfg(a), a.project, a.pairs, apply=a.apply))

    p = comp_sub.add_parser("link", parents=[common], help="设置或清除离线属性链接 <LinkAttr>")
    p.add_argument("project")
    p.add_argument("target")
    p.add_argument("source", nargs="?")
    p.add_argument("--clear", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="comp.link", handler=lambda a: comp_dom.comp_link(
        ctx.cfg(a), a.project, a.target, a.source, clear=a.clear, apply=a.apply
    ))
    # tool
    tool_p = sub.add_parser("tool", parents=[common], help="检测器内部工具链操作")
    tool_sub = tool_p.add_subparsers(dest="action", required=True)
    p = tool_sub.add_parser("list", parents=[common], help="列出检测器工具链")
    p.add_argument("project")
    p.add_argument("detector", nargs="?")
    p.set_defaults(op="tool.list", handler=lambda a: tool_dom.tool_list(ctx.cfg(a), a.project, a.detector))

    p = tool_sub.add_parser("info", parents=[common], help="查看工具属性")
    p.add_argument("project")
    p.add_argument("tool")
    p.add_argument("--compact", action="store_true", help="省略默认空值并重点展示非默认与脚本属性")
    p.set_defaults(op="tool.info", handler=lambda a: tool_dom.tool_info(ctx.cfg(a), a.project, a.tool, compact=a.compact))

    p = tool_sub.add_parser("add", parents=[common], help="向检测器挂载新工具")
    p.add_argument("project")
    p.add_argument("detector")
    p.add_argument("type")
    p.add_argument("--as", dest="as_name")
    p.add_argument("--from-project", dest="from_project")
    p.add_argument("--from", dest="from_instance")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="tool.add", handler=lambda a: tool_dom.tool_add(
        ctx.cfg(a), a.project, a.detector, a.type, as_name=a.as_name,
        from_project=a.from_project, from_instance=a.from_instance, apply=a.apply
    ))

    p = tool_sub.add_parser("del", parents=[common], help="从检测器摘除工具（默认同时清理无引用的孤立工具节点）")
    p.add_argument("project")
    p.add_argument("detector")
    p.add_argument("tool")
    p.add_argument("--purge", action="store_true", help="兼容保留：清理 XML 中对应工具组件节点（现已默认开启）")
    p.add_argument("--keep-component", dest="keep_component", action="store_true", help="仅从检测器工具列表摘除，保留 XML 中的工具组件节点")
    p.add_argument("--force", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="tool.del", handler=lambda a: tool_dom.tool_del(
        ctx.cfg(a), a.project, a.detector, a.tool,
        purge=(True if a.purge else not a.keep_component), force=a.force, apply=a.apply
    ))

    p = tool_sub.add_parser("move", parents=[common], help="调整工具在检测器中的执行顺序")
    p.add_argument("project")
    p.add_argument("detector")
    p.add_argument("tool")
    p.add_argument("pos")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="tool.move", handler=lambda a: tool_dom.tool_move(ctx.cfg(a), a.project, a.detector, a.tool, a.pos, apply=a.apply))

    p = tool_sub.add_parser("set", parents=[common], help="单个或批量修改工具参数")
    p.add_argument("project")
    p.add_argument("pairs", nargs="+")
    p.add_argument("--select")
    p.add_argument("--all", dest="all_tools", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="tool.set", handler=lambda a: tool_dom.tool_set(
        ctx.cfg(a), a.project, a.pairs, select=a.select, all_tools=a.all_tools, apply=a.apply
    ))
    # route
    route_p = sub.add_parser("route", parents=[common], help="槽位真实路由与正交连线管理")
    route_sub = route_p.add_subparsers(dest="action", required=True)
    p = route_sub.add_parser("list", parents=[common], help="列出路由与连线")
    p.add_argument("project")
    p.set_defaults(op="route.list", handler=lambda a: route_dom.route_list(ctx.cfg(a), a.project))

    p = route_sub.add_parser("check", parents=[common], help="校验路由与连线一致性")
    p.add_argument("project")
    p.set_defaults(op="route.check", handler=lambda a: route_dom.route_check(ctx.cfg(a), a.project))

    p = route_sub.add_parser("trace", parents=[common],
                             help="沿槽位路由向上追踪目标算法/检测器的真实图像源；多候选明确报 ambiguity")
    p.add_argument("project")
    p.add_argument("--algo", help="目标算法实例或工厂名（如 斑点分析工具-3 / 斑点分析工具）")
    p.set_defaults(op="route.trace", handler=lambda a: route_dom.trace_image_source(
        ctx.cfg(a), a.project, algo=a.algo
    ))

    p = route_sub.add_parser("set", parents=[common], help="设置发送槽路由并可选同步连线")
    p.add_argument("project")
    p.add_argument("source", help="发送端 组件:槽位")
    p.add_argument("targets", nargs="+", help="接收端 组件:槽位 ...")
    p.add_argument("--create", action="store_true")
    p.add_argument("--line", action="store_true")
    p.add_argument("--type", dest="slot_type", default="1")
    p.add_argument("--points", action="append", help="按接收端顺序提供正交坐标（格式: n,(x1,y1),(x2,y2),...；省略时若组件按左向右排布则自动生成）")
    p.add_argument("--from-project", dest="from_project")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="route.set", handler=lambda a: route_dom.route_set(
        ctx.cfg(a), a.project, a.source, a.targets, create_prop=a.create,
        line=a.line, slot_type=a.slot_type, points=a.points, from_project=a.from_project, apply=a.apply
    ))

    p = route_sub.add_parser("clear", parents=[common], help="清空发送槽路由及对应连线")
    p.add_argument("project")
    p.add_argument("source")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="route.clear", handler=lambda a: route_dom.route_clear(ctx.cfg(a), a.project, a.source, apply=a.apply))

    p = route_sub.add_parser("slot-add", parents=[common], help="为组件扩容接收槽位（如检测结果综合多路输入）")
    p.add_argument("project")
    p.add_argument("comp")
    p.add_argument("--from-slot")
    p.add_argument("--as", dest="as_name")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="route.slot_add", handler=lambda a: route_dom.route_slot_add(
        ctx.cfg(a), a.project, a.comp, from_slot=a.from_slot, as_name=a.as_name, apply=a.apply
    ))
