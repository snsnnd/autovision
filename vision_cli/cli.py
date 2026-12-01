"""Streamlined CLI entry point for vision_cli."""

from __future__ import annotations

import argparse
import io
import contextlib
import sys
from typing import Callable

from . import catalog, __version__
from .config import RuntimeConfig
from .domains import algo as algo_dom
from .domains import comp as comp_dom
from .domains import diagnose as diag_dom
from .domains import doctor as doctor_dom
from .domains import host as host_dom
from .domains import project as proj_dom
from .domains import route as route_dom
from .domains import runtime as rt_dom
from .domains import skill as skill_dom
from .domains import tool as tool_dom
from .envelope import CommandResult, configure_streams, emit_json, run_command


def _cfg_from_args(args: argparse.Namespace) -> RuntimeConfig:
    return RuntimeConfig.load(
        bin_dir=getattr(args, "bin_dir", None),
        project_dir=getattr(args, "project_dir", None),
        state_dir=getattr(args, "state_dir", None),
    )


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="输出统一机器可读 JSON 信封")
    common.add_argument("--bin-dir", help="覆盖 MVPlatform 运行目录（默认 D:\\vision_work\\bin_win64）")
    common.add_argument("--project-dir", help="覆盖工程 XML 目录（默认 <bin-dir>\\Project）")
    common.add_argument("--state-dir", help="覆盖备份/证据存储目录（默认 D:\\vision_work\\harness\\.state）")

    root = argparse.ArgumentParser(
        prog="vcli",
        description="精简重构版 MVP 视觉工程 CLI（工程编辑 / 宿主控制 / 在线属性 / 取图）",
        parents=[common],
    )
    root.add_argument("--version", action="version", version=f"vcli {__version__}")
    sub = root.add_subparsers(dest="domain", required=True)

    # doctor
    p = sub.add_parser("doctor", parents=[common], help="检查运行环境、DLL 与工程持有进程")
    p.set_defaults(op="doctor", handler=lambda a: doctor_dom.doctor(_cfg_from_args(a)))

    # catalog
    cat_p = sub.add_parser("catalog", parents=[common], help="扫描可用组件与脚本类型目录")
    cat_sub = cat_p.add_subparsers(dest="action", required=True)
    p = cat_sub.add_parser("list", parents=[common], help="列出可用组件/工具/脚本类型")
    p.add_argument("--kind", choices=["factory", "script", "global", "used"])
    p.add_argument("--all", dest="include_internal", action="store_true", help="包含内部组件类型")
    p.set_defaults(op="catalog.list", handler=lambda a: _catalog_list(_cfg_from_args(a), a))

    p = cat_sub.add_parser("show", parents=[common], help="查看指定类型的属性、槽位与模板工程")
    p.add_argument("type")
    p.set_defaults(op="catalog.show", handler=lambda a: _catalog_show(_cfg_from_args(a), a.type))

    # algo (built-in MVP vision algorithms)
    algo_p = sub.add_parser("algo", parents=[common], help="MVP 内置视觉算法工具发现、参数与挂载")
    algo_sub = algo_p.add_subparsers(dest="action", required=True)
    p = algo_sub.add_parser("list", parents=[common], help="按组件库或类别列出 MVP 内置视觉算法工具")
    p.add_argument("--category", choices=["preprocess", "locate", "measure", "inspect", "script", "flow"])
    p.add_argument("--lib", dest="lib_filter", help="按组件库 DLL 过滤（如 PowerCV / BasePackage）")
    p.add_argument("--ready-only", action="store_true", help="仅列出已有模板可直接挂载的算法")
    p.add_argument("--all", dest="include_all", action="store_true", help="同时包含流程/通讯组件")
    p.set_defaults(op="algo.list", handler=lambda a: algo_dom.algo_list(
        _cfg_from_args(a), category=a.category, lib_filter=a.lib_filter,
        ready_only=a.ready_only, include_all=a.include_all
    ))

    p = algo_sub.add_parser("info", parents=[common], help="查看算法默认参数、LinkAttr 与在线 schema")
    p.add_argument("type")
    p.add_argument("--live", action="store_true", help="若宿主在线则附加实时 type/range")
    p.add_argument("--url")
    p.set_defaults(op="algo.info", handler=lambda a: algo_dom.algo_info(_cfg_from_args(a), a.type, live=a.live, url=a.url))

    p = algo_sub.add_parser("add", parents=[common], help="向检测器挂载算法工具并配置参数/链接")
    p.add_argument("project")
    p.add_argument("detector")
    p.add_argument("type")
    p.add_argument("--as", dest="as_name")
    p.add_argument("--from-project", dest="from_project")
    p.add_argument("--from", dest="from_instance")
    p.add_argument("--param", action="append", dest="params", help="属性=值（可重复）")
    p.add_argument("--link", action="append", dest="links", help="属性=源组件.源属性（可重复）")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="algo.add", handler=lambda a: algo_dom.algo_add(
        _cfg_from_args(a), a.project, a.detector, a.type, as_name=a.as_name,
        from_project=a.from_project, from_instance=a.from_instance, params=a.params, links=a.links, apply=a.apply
    ))

    # skill (progressive disclosure for agents)
    sk_p = sub.add_parser("skill", parents=[common], help="渐进式披露 Agent Skill 与动态能力上下文")
    sk_sub = sk_p.add_subparsers(dest="action", required=True)
    p = sk_sub.add_parser("list", parents=[common], help="显示 L1 精简索引与可按需展开的 topic 列表")
    p.set_defaults(op="skill.list", handler=lambda a: skill_dom.skill_list(_cfg_from_args(a)))

    p = sk_sub.add_parser("show", parents=[common], help="按需读取指定 topic 的 L2 详细指南")
    p.add_argument("topic")
    p.set_defaults(op="skill.show", handler=lambda a: skill_dom.skill_show(_cfg_from_args(a), a.topic))

    p = sk_sub.add_parser("context", parents=[common], help="动态扫描当前可用算法、宿主与目标工程摘要")
    p.add_argument("--project")
    p.set_defaults(op="skill.context", handler=lambda a: skill_dom.skill_context(_cfg_from_args(a), project=a.project))

    # project
    proj_p = sub.add_parser("project", parents=[common], help="工程级离线操作与校验")
    proj_sub = proj_p.add_subparsers(dest="action", required=True)
    p = proj_sub.add_parser("list", parents=[common], help="列出所有工程及校验状态")
    p.set_defaults(op="project.list", handler=lambda a: proj_dom.project_list(_cfg_from_args(a)))

    p = proj_sub.add_parser("new", parents=[common], help="从零新建最小工程或从模板复制")
    p.add_argument("name")
    p.add_argument("--from", dest="from_project", help="从已有工程复制")
    p.add_argument("--no-webapi", action="store_true", help="不自动附加 WebApi服务")
    p.add_argument("--port", type=int, default=8090)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.new", handler=lambda a: proj_dom.project_new(
        _cfg_from_args(a), a.name, from_project=a.from_project, with_webapi=not a.no_webapi, port=a.port, apply=a.apply
    ))

    p = proj_sub.add_parser("info", parents=[common], help="查看工程结构总览")
    p.add_argument("project")
    p.set_defaults(op="project.info", handler=lambda a: proj_dom.project_info(_cfg_from_args(a), a.project))

    p = proj_sub.add_parser("validate", parents=[common], help="校验工程结构与连线一致性")
    p.add_argument("project")
    p.add_argument("--strict", action="store_true")
    p.set_defaults(op="project.validate", handler=lambda a: proj_dom.project_validate(_cfg_from_args(a), a.project, strict=a.strict))

    p = proj_sub.add_parser("resources", parents=[common], help="检查工程显式库与输入资源文件")
    p.add_argument("project")
    p.set_defaults(op="project.resources", handler=lambda a: proj_dom.project_resources(_cfg_from_args(a), a.project))

    p = proj_sub.add_parser("sync", parents=[common], help="按 JSON 声明计划单事务搭建/修改工程")
    p.add_argument("project")
    p.add_argument("--plan", required=True, help="JSON 构建计划路径")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.sync", handler=lambda a: proj_dom.project_sync(_cfg_from_args(a), a.project, plan_file=a.plan, apply=a.apply))

    p = proj_sub.add_parser("diff", parents=[common], help="语义对比两个工程（库/组件/工具/属性/链接/路由）")
    p.add_argument("project_a")
    p.add_argument("project_b")
    p.set_defaults(op="project.diff", handler=lambda a: proj_dom.project_diff(_cfg_from_args(a), a.project_a, a.project_b))

    p = proj_sub.add_parser("backup", parents=[common], help="备份工程 XML 及指纹到 state/backups")
    p.add_argument("project")
    p.add_argument("--tag")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.backup", handler=lambda a: proj_dom.project_backup(_cfg_from_args(a), a.project, tag=a.tag, apply=a.apply))

    p = proj_sub.add_parser("restore", parents=[common], help="从备份目录或 XML 恢复工程（自动先备份现有文件）")
    p.add_argument("project")
    p.add_argument("--from-backup", required=True, dest="from_backup")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.restore", handler=lambda a: proj_dom.project_restore(_cfg_from_args(a), a.project, from_backup=a.from_backup, apply=a.apply))

    p = proj_sub.add_parser("rename", parents=[common], help="安全重命名工程 XML（含严格校验与原件备份）")
    p.add_argument("project")
    p.add_argument("new_name")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.rename", handler=lambda a: proj_dom.project_rename(_cfg_from_args(a), a.project, a.new_name, apply=a.apply))

    p = proj_sub.add_parser("delete", parents=[common], help="安全删除工程 XML（删除前自动备份）")
    p.add_argument("project")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="project.delete", handler=lambda a: proj_dom.project_delete(_cfg_from_args(a), a.project, apply=a.apply))

    # comp
    comp_p = sub.add_parser("comp", parents=[common], help="顶层组件实例与属性操作")
    comp_sub = comp_p.add_subparsers(dest="action", required=True)
    p = comp_sub.add_parser("list", parents=[common], help="列出组件")
    p.add_argument("project")
    p.set_defaults(op="comp.list", handler=lambda a: comp_dom.comp_list(_cfg_from_args(a), a.project))

    p = comp_sub.add_parser("info", parents=[common], help="查看组件全部属性与子槽位")
    p.add_argument("project")
    p.add_argument("comp")
    p.set_defaults(op="comp.info", handler=lambda a: comp_dom.comp_info(_cfg_from_args(a), a.project, a.comp))

    p = comp_sub.add_parser("add", parents=[common], help="新增组件实例")
    p.add_argument("project")
    p.add_argument("type")
    p.add_argument("--as", dest="as_name")
    p.add_argument("--from-project", dest="from_project")
    p.add_argument("--from", dest="from_instance")
    p.add_argument("--no-canvas", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="comp.add", handler=lambda a: comp_dom.comp_add(
        _cfg_from_args(a), a.project, a.type, as_name=a.as_name, from_project=a.from_project,
        from_instance=a.from_instance, canvas=(False if a.no_canvas else None), apply=a.apply
    ))

    p = comp_sub.add_parser("del", parents=[common], help="删除组件实例")
    p.add_argument("project")
    p.add_argument("comp")
    p.add_argument("--force", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="comp.del", handler=lambda a: comp_dom.comp_del(_cfg_from_args(a), a.project, a.comp, force=a.force, apply=a.apply))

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
        _cfg_from_args(a), a.project, a.comp, x=a.x, y=a.y, w=a.w, h=a.h, rect=a.rect, apply=a.apply
    ))

    p = comp_sub.add_parser("get", parents=[common], help="读取离线组件属性值")
    p.add_argument("project")
    p.add_argument("key")
    p.set_defaults(op="comp.get", handler=lambda a: comp_dom.comp_get(_cfg_from_args(a), a.project, a.key))

    p = comp_sub.add_parser("set", parents=[common], help="修改离线组件属性值")
    p.add_argument("project")
    p.add_argument("pairs", nargs="+")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="comp.set", handler=lambda a: comp_dom.comp_set(_cfg_from_args(a), a.project, a.pairs, apply=a.apply))

    p = comp_sub.add_parser("link", parents=[common], help="设置或清除离线属性链接 <LinkAttr>")
    p.add_argument("project")
    p.add_argument("target")
    p.add_argument("source", nargs="?")
    p.add_argument("--clear", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="comp.link", handler=lambda a: comp_dom.comp_link(
        _cfg_from_args(a), a.project, a.target, a.source, clear=a.clear, apply=a.apply
    ))

    # tool
    tool_p = sub.add_parser("tool", parents=[common], help="检测器内部工具链操作")
    tool_sub = tool_p.add_subparsers(dest="action", required=True)
    p = tool_sub.add_parser("list", parents=[common], help="列出检测器工具链")
    p.add_argument("project")
    p.add_argument("detector", nargs="?")
    p.set_defaults(op="tool.list", handler=lambda a: tool_dom.tool_list(_cfg_from_args(a), a.project, a.detector))

    p = tool_sub.add_parser("info", parents=[common], help="查看工具属性")
    p.add_argument("project")
    p.add_argument("tool")
    p.set_defaults(op="tool.info", handler=lambda a: tool_dom.tool_info(_cfg_from_args(a), a.project, a.tool))

    p = tool_sub.add_parser("add", parents=[common], help="向检测器挂载新工具")
    p.add_argument("project")
    p.add_argument("detector")
    p.add_argument("type")
    p.add_argument("--as", dest="as_name")
    p.add_argument("--from-project", dest="from_project")
    p.add_argument("--from", dest="from_instance")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="tool.add", handler=lambda a: tool_dom.tool_add(
        _cfg_from_args(a), a.project, a.detector, a.type, as_name=a.as_name,
        from_project=a.from_project, from_instance=a.from_instance, apply=a.apply
    ))

    p = tool_sub.add_parser("del", parents=[common], help="从检测器摘除工具")
    p.add_argument("project")
    p.add_argument("detector")
    p.add_argument("tool")
    p.add_argument("--purge", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="tool.del", handler=lambda a: tool_dom.tool_del(
        _cfg_from_args(a), a.project, a.detector, a.tool, purge=a.purge, force=a.force, apply=a.apply
    ))

    p = tool_sub.add_parser("move", parents=[common], help="调整工具在检测器中的执行顺序")
    p.add_argument("project")
    p.add_argument("detector")
    p.add_argument("tool")
    p.add_argument("pos")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="tool.move", handler=lambda a: tool_dom.tool_move(_cfg_from_args(a), a.project, a.detector, a.tool, a.pos, apply=a.apply))

    p = tool_sub.add_parser("set", parents=[common], help="单个或批量修改工具参数")
    p.add_argument("project")
    p.add_argument("pairs", nargs="+")
    p.add_argument("--select")
    p.add_argument("--all", dest="all_tools", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="tool.set", handler=lambda a: tool_dom.tool_set(
        _cfg_from_args(a), a.project, a.pairs, select=a.select, all_tools=a.all_tools, apply=a.apply
    ))

    # route
    route_p = sub.add_parser("route", parents=[common], help="槽位真实路由与正交连线管理")
    route_sub = route_p.add_subparsers(dest="action", required=True)
    p = route_sub.add_parser("list", parents=[common], help="列出路由与连线")
    p.add_argument("project")
    p.set_defaults(op="route.list", handler=lambda a: route_dom.route_list(_cfg_from_args(a), a.project))

    p = route_sub.add_parser("check", parents=[common], help="校验路由与连线一致性")
    p.add_argument("project")
    p.set_defaults(op="route.check", handler=lambda a: route_dom.route_check(_cfg_from_args(a), a.project))

    p = route_sub.add_parser("set", parents=[common], help="设置发送槽路由并可选同步连线")
    p.add_argument("project")
    p.add_argument("source", help="发送端 组件:槽位")
    p.add_argument("targets", nargs="+", help="接收端 组件:槽位 ...")
    p.add_argument("--create", action="store_true")
    p.add_argument("--line", action="store_true")
    p.add_argument("--type", dest="slot_type", default="1")
    p.add_argument("--points", action="append", help="按接收端顺序提供正交坐标")
    p.add_argument("--from-project", dest="from_project")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="route.set", handler=lambda a: route_dom.route_set(
        _cfg_from_args(a), a.project, a.source, a.targets, create_prop=a.create,
        line=a.line, slot_type=a.slot_type, points=a.points, from_project=a.from_project, apply=a.apply
    ))

    p = route_sub.add_parser("clear", parents=[common], help="清空发送槽路由及对应连线")
    p.add_argument("project")
    p.add_argument("source")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="route.clear", handler=lambda a: route_dom.route_clear(_cfg_from_args(a), a.project, a.source, apply=a.apply))

    p = route_sub.add_parser("slot-add", parents=[common], help="为组件扩容接收槽位（如检测结果综合多路输入）")
    p.add_argument("project")
    p.add_argument("comp")
    p.add_argument("--from-slot")
    p.add_argument("--as", dest="as_name")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="route.slot_add", handler=lambda a: route_dom.route_slot_add(
        _cfg_from_args(a), a.project, a.comp, from_slot=a.from_slot, as_name=a.as_name, apply=a.apply
    ))

    # host
    host_p = sub.add_parser("host", parents=[common], help="MVPlatform/MVP_Console 宿主控制、日志与身份核验")
    host_sub = host_p.add_subparsers(dest="action", required=True)
    p = host_sub.add_parser("status", parents=[common], help="查询当前 exe 对应的宿主进程状态")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--check", action="store_true", help="未运行返回 1")
    p.set_defaults(op="host.status", handler=lambda a: host_dom.host_status(_cfg_from_args(a), target=a.target, check=a.check))

    p = host_sub.add_parser("state", parents=[common], help="汇总宿主进程、WebApi、当前工程、工作状态与待固化计划")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--url")
    p.set_defaults(op="host.state", handler=lambda a: host_dom.host_state(_cfg_from_args(a), target=a.target, url=a.url))

    p = host_sub.add_parser("verify", parents=[common], help="核验宿主进程、工程身份、WebApi 与组件树")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--project")
    p.add_argument("--allow-empty", action="store_true")
    p.add_argument("--url")
    p.set_defaults(op="host.verify", handler=lambda a: host_dom.host_verify(
        _cfg_from_args(a), target=a.target, project=a.project, allow_empty=a.allow_empty, url=a.url
    ))

    p = host_sub.add_parser("start", parents=[common], help="启动宿主并支持后台无焦点/隐藏运行")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--project")
    p.add_argument("--run", action="store_true")
    p.add_argument("--ensure-webapi", action="store_true")
    p.add_argument("--webapi-port", type=int)
    p.add_argument("--window", choices=["minimized", "hidden", "normal"], default="minimized",
                   help="窗口模式：minimized（后台最小化不抢焦点）/ hidden（打开后隐藏）/ normal")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(op="host.start", handler=lambda a: host_dom.host_start(
        _cfg_from_args(a), target=a.target, project=a.project, run=a.run, ensure_webapi=a.ensure_webapi,
        webapi_port=a.webapi_port, window_mode=a.window, dry_run=a.dry_run
    ))

    p = host_sub.add_parser("stop", parents=[common], help="优雅停止宿主并自动固化待写入的属性计划")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--save", dest="save", action="store_true", default=None)
    g.add_argument("--discard", dest="save", action="store_false")
    p.add_argument("--force", action="store_true")
    p.add_argument("--timeout", type=float, default=8.0)
    p.add_argument("--no-persist", action="store_true", help="跳过关闭时自动回写待固化属性计划")
    p.add_argument("--project", help="显式指定待固化工程名（默认从运行中宿主读取）")
    p.add_argument("--url")
    p.set_defaults(op="host.stop", handler=lambda a: host_dom.host_stop(
        _cfg_from_args(a), target=a.target, save=a.save, force=a.force, timeout=a.timeout,
        no_persist=a.no_persist, project=a.project, url=a.url
    ))

    p = host_sub.add_parser("logs", parents=[common], help="读取并解码 GBK 平台运行日志")
    p.add_argument("--tail", type=int, default=50)
    p.add_argument("--errors", action="store_true")
    p.add_argument("--day", help="YYYYMMDD，默认今天")
    p.set_defaults(op="host.logs", handler=lambda a: host_dom.host_logs(
        _cfg_from_args(a), tail=a.tail, errors_only=a.errors, day=a.day
    ))

    cfg_p = host_sub.add_parser("cfg", parents=[common], help="MVPlatform.cfg / MVP_Console.cfg 读写")
    cfg_sub = cfg_p.add_subparsers(dest="cfg_action", required=True)
    p = cfg_sub.add_parser("get", parents=[common], help="读取 cfg")
    p.add_argument("key", nargs="?")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.set_defaults(op="host.cfg.get", handler=lambda a: host_dom.cfg_get(_cfg_from_args(a), a.key, target=a.target))

    p = cfg_sub.add_parser("set", parents=[common], help="写入 cfg")
    p.add_argument("pairs", nargs="+")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="host.cfg.set", handler=lambda a: host_dom.cfg_set(_cfg_from_args(a), a.pairs, apply=a.apply, target=a.target))

    # attr
    attr_p = sub.add_parser("attr", parents=[common], help="在线 WebApi 组件属性读写")
    attr_sub = attr_p.add_subparsers(dest="action", required=True)
    p = attr_sub.add_parser("list", parents=[common], help="列出在线组件")
    p.add_argument("--url")
    p.set_defaults(op="attr.list", handler=lambda a: rt_dom.attr_list(_cfg_from_args(a), url=a.url))

    p = attr_sub.add_parser("info", parents=[common], help="读取在线组件属性 schema")
    p.add_argument("comp")
    p.add_argument("--url")
    p.set_defaults(op="attr.info", handler=lambda a: rt_dom.attr_info(_cfg_from_args(a), a.comp, url=a.url))

    p = attr_sub.add_parser("get", parents=[common], help="读取在线属性值")
    p.add_argument("keys", nargs="+")
    p.add_argument("--url")
    p.set_defaults(op="attr.get", handler=lambda a: rt_dom.attr_get(_cfg_from_args(a), a.keys, url=a.url))

    p = attr_sub.add_parser("set", parents=[common], help="写入在线属性并读回校验")
    p.add_argument("pairs", nargs="+")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--persist", action="store_true", help="将已校验的在线修改记入持久化计划，在 host stop 时自动写回 XML")
    p.add_argument("--project", help="配合 --persist 指定工程名（默认自动查询宿主）")
    p.add_argument("--url")
    p.set_defaults(op="attr.set", handler=lambda a: rt_dom.attr_set(
        _cfg_from_args(a), a.pairs, strict=a.strict, persist=a.persist, project=a.project, url=a.url
    ))

    p = attr_sub.add_parser("cmd", parents=[common], help="调用 WebApi execute-cmd-json 并自动二次解包响应 JSON")
    p.add_argument("cmd_json", help="JSON 指令字符串")
    p.add_argument("--url")
    p.set_defaults(op="attr.cmd", handler=lambda a: rt_dom.attr_cmd(_cfg_from_args(a), a.cmd_json, url=a.url))

    # snap
    p = sub.add_parser("snap", parents=[common], help="同步采图与指标快照")
    p.add_argument("comp")
    p.add_argument("--attrs", help="逗号分隔属性名")
    p.add_argument("--image", help="指定图像属性名")
    p.add_argument("--out", help="图像输出路径")
    p.add_argument("--png", action="store_true")
    p.add_argument("--wait", type=float, default=0.0)
    p.add_argument("--sync-comp", help="计数同步组件")
    p.add_argument("--url")
    p.set_defaults(op="snap", handler=lambda a: _snap(_cfg_from_args(a), a))

    # diagnose
    p = sub.add_parser("diagnose", parents=[common], help="四段式工程健康检查、监控探测与日志故障定位")
    p.add_argument("project")
    p.add_argument("--live", action="store_true", help="实时探测在线 WebApi 监控指标")
    p.add_argument("--tail", type=int, default=40, help="提取最近错误日志行数")
    p.add_argument("--url")
    p.set_defaults(op="diagnose", handler=lambda a: diag_dom.diagnose_project(
        _cfg_from_args(a), a.project, live=a.live, log_tail=a.tail, url=a.url
    ))

    return root


def _catalog_list(cfg: RuntimeConfig, args: argparse.Namespace) -> CommandResult:
    rows = catalog.list_types(cfg, kind=args.kind, include_internal=args.include_internal)
    lines = [f"{r['name']:24s} {r['kind']:8s} {r['status']:16s} libs={','.join(r['libs'])}" for r in rows]
    return CommandResult(data={"count": len(rows), "types": rows}, text="\n".join(lines))


def _catalog_show(cfg: RuntimeConfig, comp_type: str) -> CommandResult:
    info = catalog.show_type(cfg, comp_type)
    lines = [f"类型: {info['name']} ({info['kind']})", f"模板: {info['templates']}"]
    return CommandResult(data=info, text="\n".join(lines))


def _snap(cfg: RuntimeConfig, args: argparse.Namespace) -> CommandResult:
    attrs = None
    if args.attrs is not None:
        attrs = [x.strip() for x in args.attrs.split(",") if x.strip()]
    return rt_dom.snap(
        cfg,
        args.comp,
        attrs=attrs,
        image_attr=args.image,
        out=args.out,
        png=args.png,
        wait=args.wait,
        sync_comp=args.sync_comp,
        url=args.url,
    )


def main(argv: list[str] | None = None) -> int:
    configure_streams()
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    parse_err = io.StringIO()
    try:
        with contextlib.redirect_stderr(parse_err):
            args = parser.parse_args(raw)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        if "--json" in raw and code != 0:
            lines = parse_err.getvalue().strip().splitlines()
            emit_json({
                "ok": False,
                "returncode": code,
                "operation": "cli.parse",
                "phase": "parse",
                "data": {},
                "error": lines[-1] if lines else "参数解析失败",
            })
            return code
        if parse_err.getvalue():
            print(parse_err.getvalue(), file=sys.stderr, end="")
        return code

    op = getattr(args, "op", "cli")
    as_json = bool(getattr(args, "json", False))
    handler: Callable[[], CommandResult] = lambda: args.handler(args)
    return run_command(op, as_json, handler)


def entrypoint() -> int:
    return main(sys.argv[1:])
