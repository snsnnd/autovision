# -*- coding: utf-8 -*-
"""VisionCLI 命令行入口。

结构：**每个软件自带一整套子命令**，顶层只留跨软件的公共能力。

    mvpcli status | about | log ... | project ... | ui ... | window ...
    mvpcli mvp   start|stop|status|cfg|comp|tool|route|link|lib|files|script|stat|attr|run
    mvpcli pcp   start|stop|status|board|flash|desc|check|sh
    mvpcli qapp  start|stop|status|cfg|ui|script|sim|api|doc|pylib
    mvpcli console / virpcp / sim   start|stop|status (+ virpcp cfg)

层级约定：
  文件级（不启动软件）  project / mvp comp,tool,route,link,lib,files / pcp board,desc,check / qapp ui,script
  协议级（要进程在跑）  mvp attr(HTTP) / qapp sim(JSON) / cfg(改完需重启)
  点窗口（要管理员桥）  mvp run / ui ops —— 每条都会显式提示需 UAC
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import (__version__, attrops, cfgio, flashops, logops, mvpops, paths, pcpops,
               procs, projectops, qappops, uiops)

APPS_DOC = {
    "mvp": "MVP 视觉工程平台（MVPlatform.exe）",
    "pcp": "PCP 工程编辑器（PCPlatform.exe）",
    "qapp": "QApp 操作员界面（MVP_QApp.exe）",
    "virpcp": "PCP 虚拟下位机（VirQt.exe）",
    "console": "MVP 精简运行入口（MVP_Console.exe）",
    "sim": "QApp 界面脚本模拟器（QAppSimulator.exe）",
}

STARTPROJECT_EXT = {"qapp": ".xml"}   # qapp 的 StartProject 带 .xml 后缀（cfg 现值为证）


# ---------------------------------------------------------------- 通用工具
def _out(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _width(s: str) -> int:
    """终端显示宽度：中日韩全角字符占 2 列，否则表格会错位。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def pad(s: str, width: int) -> str:
    return str(s) + " " * max(0, width - _width(str(s)))


def _project_name(path_like: str, key: str) -> str:
    p = Path(path_like)
    stem = p.stem if p.suffix.lower() == ".xml" else p.name
    ext = STARTPROJECT_EXT.get(key, "")
    return stem + ext if ext else stem


# ---------------------------------------------------------------- 生命周期
def _plan_cfg(key: str, args) -> list[str]:
    spec = paths.spec(key)
    if not spec.get("cfg"):
        raise SystemExit("%s 没有配置文件，无法自动装载工程" % spec["label"])
    pairs = []
    if getattr(args, "project", None):
        pairs.append("StartProject=" + _project_name(args.project, key))
        if key == "qapp":
            # qapp 的 StartProject 只有在 AotuLoadProject=true 时才生效
            pairs.append("AotuLoadProject=true")
    if getattr(args, "autorun", False):
        pairs.append("AutoRun=true")
    return pairs


def _do_start(args) -> int:
    key = args.app
    if args.project or args.autorun:
        if args.dry_run:
            print("DRY-RUN 将写 cfg: %s" % _plan_cfg(key, args))
            return procs.start(key, args.args or [], dry_run=True)
        pairs = _plan_cfg(key, args)
        if pairs:
            cfgio.set_values(key, pairs, apply=True)
    return procs.start(key, args.args or [], dry_run=args.dry_run)


def _do_stop(args) -> int:
    return procs.stop(args.app, force=args.force, timeout=args.timeout)


def _do_status(args) -> int:
    d = procs.status(args.app)
    if args.json:
        _out(d)
    else:
        print("%s %s" % (pad(args.app, 9), d["label"]))
        print("         状态: %s" % ("运行中 pid=" + ",".join(map(str, d["pids"]))
                                   if d["running"] else "未运行"))
        print("         exe: %s%s" % (d["exe"], "" if d["exe_exists"] else "  (缺失!)"))
        if d.get("cwd"):
            print("         cwd: %s" % d["cwd"])
        if d.get("rss_mb") is not None:
            print("         内存: %.1f MB" % d["rss_mb"])
        if d.get("cfg"):
            print("         cfg: %s" % d["cfg"])
    return 0 if d["running"] else 1


def _add_lifecycle(s, key: str) -> None:
    p = s.add_parser("start", help="启动该程序（按其所在目录为工作目录）")
    p.add_argument("--project", help="启动前把 StartProject 写进 cfg（要求程序当前未运行）")
    p.add_argument("--autorun", action="store_true", help="同时置 AutoRun=true")
    p.add_argument("--dry-run", action="store_true", help="只打印命令/计划，不执行")
    p.add_argument("--args", nargs=argparse.REMAINDER, help="透传额外参数")
    p.set_defaults(handler=_do_start)

    p = s.add_parser("stop", help="优雅关闭（给窗口发 WM_CLOSE）")
    p.add_argument("--force", action="store_true", help="超时后强制结束（须用户明确授权）")
    p.add_argument("--timeout", type=float, default=procs.WAIT_EXIT_S)
    p.set_defaults(handler=_do_stop)

    p = s.add_parser("status", help="运行状态")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=_do_status)


def _add_cfg(s, key: str) -> None:
    p = s.add_parser("cfg", help="本程序配置文件读写（写入要求程序已关闭）")
    t = p.add_subparsers(dest="cfgcmd", required=True)
    q = t.add_parser("show", help="查看配置项")
    q.add_argument("--app", default=key, help=argparse.SUPPRESS)
    q.set_defaults(handler=lambda a: cfgio.show(a.app))
    q = t.add_parser("set", help="修改（先预览，加 --apply 才写盘）")
    q.add_argument("pairs", nargs="+", help="TAG=VALUE ...")
    q.add_argument("--apply", action="store_true", help="执行写入（自动先备份）")
    q.add_argument("--app", default=key, help=argparse.SUPPRESS)
    q.set_defaults(handler=lambda a: cfgio.set_values(a.app, a.pairs, apply=a.apply))


# ---------------------------------------------------------------- MVP 内部
def _add_mvp(s) -> None:
    p = s.add_parser("comp", help="组件实例：列表/详情/读写属性")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="顶层组件 + 画布/工具链/连线标记")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: mvpops.comp_list(a.name))
    q = t.add_parser("info", help="单个组件的全部属性与槽位")
    q.add_argument("name")
    q.add_argument("comp")
    q.set_defaults(handler=lambda a: mvpops.comp_info(a.name, a.comp))
    q = t.add_parser("get", help="读属性: comp get <工程> <组件.属性>")
    q.add_argument("name")
    q.add_argument("key")
    q.set_defaults(handler=lambda a: mvpops.comp_get(a.name, a.key))
    q = t.add_parser("set", help="写属性（预览不落盘）")
    q.add_argument("name")
    q.add_argument("key")
    q.add_argument("value")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: mvpops.comp_set(a.name, a.key, a.value, a.apply))

    p = s.add_parser("tool", help="检测器工具链（图像处理对象列表挂载的工具）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="按检测器分组列出工具")
    q.add_argument("name")
    q.add_argument("--insp", help="只看某个检测器")
    q.set_defaults(handler=lambda a: mvpops.tool_list(a.name, a.insp))
    q = t.add_parser("info", help="某个工具的参数")
    q.add_argument("name")
    q.add_argument("tool")
    q.set_defaults(handler=lambda a: mvpops.tool_info(a.name, a.tool))
    q = t.add_parser("set", help="改工具参数: tool set <工程> <工具名.属性> <值>")
    q.add_argument("name")
    q.add_argument("key")
    q.add_argument("value")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: mvpops.tool_set(a.name, a.key, a.value, a.apply))

    p = s.add_parser("route", help="槽位连线（真实路由 = 发送槽的接收槽位列表）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出全部发送槽路由")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: mvpops.route_list(a.name))
    q = t.add_parser("set", help="改一个发送槽的接收端: route set <工程> <发送槽> <组件:槽;...>")
    q.add_argument("name")
    q.add_argument("slot")
    q.add_argument("endpoints")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: mvpops.route_set(a.name, a.slot, a.endpoints, a.apply))

    p = s.add_parser("link", help="属性链接 <LinkAttr>（属性值实时取自另一个属性）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出全部属性链接")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: mvpops.link_list(a.name))
    q = t.add_parser("set", help="建立链接: link set <工程> <组件.属性> <源组件.源属性>")
    q.add_argument("name")
    q.add_argument("key")
    q.add_argument("source")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: mvpops.link_set(a.name, a.key, a.source, a.apply))
    q = t.add_parser("clear", help="删除链接（值固定为当前 <Val>）")
    q.add_argument("name")
    q.add_argument("key")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: mvpops.link_clear(a.name, a.key, a.apply))

    p = s.add_parser("lib", help="已使用的库文件 / Com_dll 组件库")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出工程用到的库与对应 DLL")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: mvpops.lib_list(a.name))

    p = s.add_parser("files", help="工程附属目录文件清单")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出附属目录与关键文件")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: mvpops.files_list(a.name))

    p = s.add_parser("script", help="C 脚本（组件源代码文件 + 离线测试）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出工程引用的 C 脚本")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: mvpops.script_list(a.name))
    q = t.add_parser("show", help="打印脚本源码（GBK）")
    q.add_argument("name")
    q.add_argument("owner", help="组件名，如 结果控制器-10")
    q.add_argument("-n", "--tail", type=int, default=0, help="只看最后 N 行")
    q.set_defaults(handler=lambda a: mvpops.script_show(a.name, a.owner, a.tail))
    q = t.add_parser("test", help="MVPScriptTest 离线跑（libtcc JIT + Mock，不启动 GUI）")
    q.add_argument("file", help="脚本路径，如 Com_dll\\demo_com.c 或 Project\\test\\result_controller.c")
    q.add_argument("--attr", action="append", default=[], help="组件.属性=值，可重复")
    q.add_argument("--timeout", type=float, default=60.0)
    q.set_defaults(handler=lambda a: mvpops.script_test(a.file, a.attr, a.timeout))

    p = s.add_parser("stat", help="统计与记录文件（log 目录，非 .log）")
    t = p.add_subparsers(dest="sub", required=True)
    t.add_parser("list", help="列出数据保存/登录/班次记录").set_defaults(
        handler=lambda a: mvpops.stat_list())
    q = t.add_parser("show", help="查看某个记录文件（GBK）")
    q.add_argument("file")
    q.add_argument("-n", "--tail", type=int, default=50)
    q.add_argument("--grep")
    q.set_defaults(handler=lambda a: mvpops.stat_show(a.file, a.tail, a.grep))

    _add_attr(s)

    # ---- 必须点窗口 ----
    p = s.add_parser("run", help="必须点窗口的操作（需先 mvpcli ui bridge-start，会弹 UAC）")
    t = p.add_subparsers(dest="sub", required=True)
    t.add_parser("login", help="登录框发 IDOK(1)（协议 §10.1 实测）").set_defaults(
        handler=lambda a: mvpops.run_login())
    q = t.add_parser("open", help="打开工程：ID_FILE_OPEN → Edit1045 填名 → IDOK")
    q.add_argument("name")
    q.add_argument("--handle", type=int, help="文件对话框句柄（不给则 inspect 自动找）")
    q.add_argument("--title", default="打开", help="按标题找对话框（默认“打开”）")
    q.set_defaults(handler=lambda a: mvpops.run_open(a.name, a.handle, a.title))
    q = t.add_parser("start", help="点工具栏“启动”（坐标来自 test 工程实测，需截图核对）")
    q.add_argument("--x", type=float, help="覆盖相对 x（默认 0.657）")
    q.add_argument("--y", type=float, help="覆盖相对 y（默认 0.5）")
    q.set_defaults(handler=lambda a: mvpops.run_start(a.x, a.y))
    q = t.add_parser("stop", help="点工具栏“停止”（默认 0.732,0.5）")
    q.add_argument("--x", type=float)
    q.add_argument("--y", type=float)
    q.set_defaults(handler=lambda a: mvpops.run_stop(a.x, a.y))
    t.add_parser("close", help="WM_CLOSE 关闭 MVPlatform").set_defaults(
        handler=lambda a: mvpops.run_close())


# ---------------------------------------------------------------- Web 属性
def _add_attr(s) -> None:
    p = s.add_parser("attr", help="Web 属性接口（Com_dll/WebApi.dll，需服务已启用）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("discover", help="探测 MVPlatform 监听的 Web 地址")
    q.add_argument("--port", type=int, help="跳过探测，直接用该端口")
    q.add_argument("--timeout", type=float, default=1.2)
    q.set_defaults(handler=lambda a: _do_discover(a))
    q = t.add_parser("components", help="只读列出组件")
    q.add_argument("--url")
    q.set_defaults(handler=lambda a: attrops.components(a.url))
    q = t.add_parser("info", help="只读查看某组件属性清单")
    q.add_argument("comp")
    q.add_argument("--url")
    q.set_defaults(handler=lambda a: attrops.component_info(a.url, a.comp))
    q = t.add_parser("get", help="读属性: attr get 组件.属性 ...")
    q.add_argument("attrs", nargs="+")
    q.add_argument("--url")
    q.set_defaults(handler=lambda a: attrops.get_attrs(a.url, a.attrs))
    q = t.add_parser("set", help="写属性: attr set 组件.属性=值 ...")
    q.add_argument("pairs", nargs="+")
    q.add_argument("--url")
    q.set_defaults(handler=lambda a: attrops.set_attrs(a.url, a.pairs))


def _do_discover(args) -> int:
    print(attrops.discover(timeout=args.timeout, ports=[args.port] if args.port else None))
    return 0


# ---------------------------------------------------------------- PCP 内部
def _add_pcp(s) -> None:
    p = s.add_parser("board", help="PCP_BOARD.xml 板卡端口表")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出 35 个端口与说明")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: pcpops.board_list(a.json))
    q = t.add_parser("info", help="单个端口说明")
    q.add_argument("port")
    q.set_defaults(handler=lambda a: pcpops.board_info(a.port))

    p = s.add_parser("flash", help="VirPCP/flash*.pcp 虚拟机工程（只读）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="全部 flash 概览")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: flashops.list_flash(a.json))
    q = t.add_parser("objects", help="某个 flash 的对象实例")
    q.add_argument("n")
    q.set_defaults(handler=lambda a: flashops.show_flash(a.n, None, as_json=True))
    q = t.add_parser("show", help="打印 flash 或单个对象")
    q.add_argument("n")
    q.add_argument("--obj")
    q.set_defaults(handler=lambda a: flashops.show_flash(a.n, a.obj))
    q = t.add_parser("validate", help="核对 NUL / 尾部残留（不截断）")
    q.add_argument("n")
    q.set_defaults(handler=lambda a: flashops.validate_flash(a.n))

    p = s.add_parser("desc", help="工程的 PCP 接口描述（IOAddress / 属性映射）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="只读查看")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: pcpops.desc_list(a.name))
    q = t.add_parser("set", help="改写入动作或属性映射（预览，--apply 才写盘）")
    q.add_argument("name")
    q.add_argument("--slot", help="输入槽位名（写入动作），如 闪烁")
    q.add_argument("--map", dest="mapping", help="属性映射节点名，如 PCP继电器状态")
    q.add_argument("--io", help="IOAddress，形如 输出端子-1.输入信号")
    q.add_argument("--attr", help="AttrName，MVP 属性引用或常量")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: pcpops.desc_set(a.name, a.slot, a.mapping,
                                                     a.io, a.attr, a.apply))

    p = s.add_parser("check", help="离线校验 IOAddress（对 flash + 板卡 + MVP 工程交叉验证）")
    p.add_argument("name")
    p.add_argument("--flash", help="flash 序号 0..5，默认取最小号")
    p.set_defaults(handler=lambda a: pcpops.check(a.name, a.flash))

    s.add_parser("sh", help="PCPlatform/pcp_sh 烧写脚本清单").set_defaults(
        handler=lambda a: pcpops.sh_list())


# ---------------------------------------------------------------- QApp 内部
def _add_qapp(s) -> None:
    p = s.add_parser("ui", help="界面文件 .ui 与 UITemplate 同步")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出 ui/*.ui 的控件与绑定数")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: qappops.ui_list(a.name))
    q = t.add_parser("widgets", help="某个 .ui 的控件与 whatsThis")
    q.add_argument("name")
    q.add_argument("file")
    q.set_defaults(handler=lambda a: qappops.ui_widgets(a.name, a.file))
    q = t.add_parser("check", help="离线完整性：工具页是否齐、objectName 是否重复、main.py 引用")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: qappops.ui_check(a.name))
    q = t.add_parser("sync", help="UITemplate 生成/刷新界面（须先退出 MVP/QApp/Designer）")
    q.add_argument("name")
    q.add_argument("--layout", choices=("standard", "preserve"), default="standard",
                   help="standard=含布局修复；preserve=完全不动排版")
    q.add_argument("--apply", action="store_true", help="备份并写入（否则仅预览）")
    q.set_defaults(handler=lambda a: qappops.ui_sync(a.name, a.layout, a.apply))

    p = s.add_parser("script", help="QApp 的 main.py")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出工程的 Python 脚本")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: qappops.script_list(a.name))
    q = t.add_parser("check", help="语法编译 + objectName 绑定核对（不执行）")
    q.add_argument("name")
    q.add_argument("--syntax-only", action="store_true")
    q.set_defaults(handler=lambda a: qappops.script_check(a.name, a.syntax_only))

    s.add_parser("pylib", help="pyLib 里界面脚本可用的模块").set_defaults(
        handler=lambda a: qappops.pylib_list())

    _add_sim(s)

    p = s.add_parser("api", help="查询模拟器注册的 PythonQt/MVP 类")
    p.add_argument("class_name", nargs="?")
    p.add_argument("--dir", action="store_true", help="只列目录")
    p.set_defaults(handler=lambda a: qappops.query_api(a.class_name, a.dir))
    s.add_parser("doc", help="打印 sim 支持的命令表").set_defaults(
        handler=lambda a: qappops.show_api_doc())


def _add_sim(s) -> None:
    p = s.add_parser("sim", help="QAppSimulator stdin/stdout JSON 协议（无窗口）")
    t = p.add_subparsers(dest="simop", required=True)

    q = t.add_parser("run-script", help="加载并执行工程 main.py")
    q.add_argument("--script", required=True)
    q.add_argument("--project", help="工程目录")
    q = t.add_parser("trigger", help="触发 sigRecvImage/sigRefreshData/sigAsyncAddWorkInfo")
    q.add_argument("signal")
    q.add_argument("--inspector", help="检测器名（sigRecvImage 必填）")
    q.add_argument("--msg-level", type=int, default=0)
    q.add_argument("--content", default="")
    q = t.add_parser("send-msg", help="模拟 MVP.SendMessage()")
    q.add_argument("sender")
    q.add_argument("msg_id")
    q.add_argument("data", nargs="?", default="")
    q = t.add_parser("get-attr", help="读 MVP 属性（组件名-编号.属性名）")
    q.add_argument("key")
    q = t.add_parser("set-attr", help="写 MVP 属性")
    q.add_argument("key")
    q.add_argument("value")
    q = t.add_parser("widget", help="查询控件状态")
    q.add_argument("name")
    q = t.add_parser("table", help="读取表格数据")
    q.add_argument("name")
    q = t.add_parser("pyvar", help="读被测脚本的模块级变量")
    q.add_argument("name")
    q = t.add_parser("human-verify", help="弹人工确认对话框")
    q.add_argument("question")
    q.add_argument("--timeout", type=int, default=0)
    q = t.add_parser("batch", help="按 JSON 文件批量下发协议命令")
    q.add_argument("file")
    t.add_parser("quit", help="关闭模拟器")
    p.set_defaults(handler=_sim_handler)


def _sim_handler(args) -> int:
    return qappops.run_op(args.simop, args)


# ---------------------------------------------------------------- 顶层公共
def _add_project(sub) -> None:
    g = sub.add_parser("project", help="MVP 工程文件：盘点 / 校验 / 备份 / 新建")
    s = g.add_subparsers(dest="cmd2", required=True)

    p = s.add_parser("list", help="列出 Project/*.xml 及 VerifyFileLen 校验")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=_project_list)

    s.add_parser("holders", help="检查是否有程序持有工程（写工程前必须为“无”）").set_defaults(
        handler=lambda a: projectops.holders())

    p = s.add_parser("validate", help="重算 VerifyFileLen 并做结构自检（只读）")
    p.add_argument("name", nargs="?", help="工程名（默认全部）")
    p.set_defaults(handler=_project_validate)

    p = s.add_parser("info", help="单个工程概览（JSON）")
    p.add_argument("name")
    p.set_defaults(handler=lambda a: _out(projectops.summary(paths.project_file(a.name))))

    p = s.add_parser("new", help="从模板复制出新工程（主 XML + 附属目录）")
    p.add_argument("name", help="新工程名")
    p.add_argument("--from", dest="src", required=True, help="模板工程名，如 test")
    p.add_argument("--apply", action="store_true", help="执行复制（否则仅预览）")
    p.set_defaults(handler=_project_new)

    p = s.add_parser("backup", help="指纹备份工程文件")
    p.add_argument("names", nargs="+")
    p.add_argument("--dest")
    p.set_defaults(handler=_project_backup)

    p = s.add_parser("verify", help="按 manifest 复核文件是否被改动")
    p.add_argument("manifest")
    p.set_defaults(handler=lambda a: projectops.verify(Path(a.manifest)))


def _project_list(args) -> int:
    rows = projectops.list_projects()
    if args.json:
        _out(rows)
    else:
        projectops.list_as_table(rows)
    return 0


def _project_backup(args) -> int:
    projectops.backup(args.names, Path(args.dest) if args.dest else None)
    return 0


def _project_validate(args) -> int:
    names = [args.name] if args.name else [p.stem for p in sorted(paths.PROJECT_DIR.glob("*.xml"))]
    bad = 0
    for n in names:
        path = paths.project_file(n)
        ok, msgs = projectops.validate_file(path)
        print("%s  %s" % ("OK  " if ok else "FAIL", path.name))
        for m in msgs:
            print("      " + m)
        bad += 0 if ok else 1
    if len(names) > 1:
        print("-" * 50)
        print("%d 个工程，%d 个异常" % (len(names), bad))
    return 0 if not bad else 4


def _project_new(args) -> int:
    import shutil

    src = paths.project_file(args.src)
    dst = paths.PROJECT_DIR / (Path(args.name).stem + ".xml")
    if dst.exists():
        raise SystemExit("目标已存在: %s" % dst)
    rc = projectops.holders()
    if rc:
        raise SystemExit(rc)
    src_dir = src.with_suffix("")
    dst_dir = dst.with_suffix("")
    print("# 新建工程 %s  ← 模板 %s" % (dst.name, src.name))
    print("  主 XML: %d 字节" % src.stat().st_size)
    print("  附属目录: %s%s" % (src_dir.name, "（存在，一并复制）" if src_dir.exists() else "（无）"))
    print("  说明: 内容按字节复制，VerifyFileLen（=文件 GBK 字节数）天然仍有效。")
    if not args.apply:
        print("\n预览未执行。确认后加 --apply。")
        return 0
    shutil.copy2(src, dst)
    if src_dir.exists():
        shutil.copytree(src_dir, dst_dir)
    ok, msgs = projectops.validate_file(dst)
    for m in msgs:
        print("  " + m)
    if not ok:
        raise SystemExit("新工程校验失败: %s" % dst)
    print("OK 已创建: %s%s" % (dst, " + %s/" % dst_dir.name if dst_dir.exists() else ""))
    print("用: mvpcli mvp start --project %s" % dst.stem)
    return 0


def _add_log(sub) -> None:
    g = sub.add_parser("log", help="MVP 运行日志（log/*.log，GBK 自动转码）")
    s = g.add_subparsers(dest="cmd2", required=True)
    s.add_parser("list", help="列出日志文件").set_defaults(handler=lambda a: logops.list_logs())

    p = s.add_parser("show", help="查看日志内容")
    p.add_argument("--date", help="YYYY-MM-DD 或 YYYYMMDD（默认今天，取不到则用最新）")
    p.add_argument("--file", help="直接指定日志文件")
    p.add_argument("-n", "--tail", type=int, default=0, help="只看最后 N 行")
    p.add_argument("--grep", help="正则过滤")
    p.add_argument("--errors", action="store_true", help="只看错误/失败相关行")
    p.add_argument("--pcp", action="store_true", help="只看 PCP: 前缀（下位机转发）")
    p.add_argument("--line-num", action="store_true", help="显示原文件行号")
    p.add_argument("--out", help="结果另存为 UTF-8 文件")
    p.set_defaults(handler=_log_show)


def _log_show(args) -> int:
    return logops.show(args.date, args.tail, args.grep, args.errors, args.pcp,
                       args.file, args.out, args.line_num)


def _add_ui(sub) -> None:
    g = sub.add_parser("ui", help="窗口只读侦查 + 管理员 UI 桥（协议接口优先于点窗口）")
    s = g.add_subparsers(dest="cmd2", required=True)
    s.add_parser("bridge-status", help="UI 桥是否在运行").set_defaults(
        handler=lambda a: uiops.bridge_status())
    s.add_parser("bridge-start", help="以管理员身份启动 UI 桥（弹 UAC）").set_defaults(
        handler=lambda a: uiops.bridge_start())
    s.add_parser("bridge-stop", help="让 UI 桥退出").set_defaults(
        handler=lambda a: uiops.bridge_stop())

    p = s.add_parser("window", help="只读：枚举窗口/截图/恢复（普通权限）")
    p.add_argument("action", choices=uiops.WINDOW_ACTIONS)
    p.add_argument("--process", default="", help="逗号分隔进程名，空=整屏")
    p.add_argument("--out", default="", help="截图输出 PNG")
    p.set_defaults(handler=lambda a: uiops.window_tools(a.action, a.process, a.out))

    p = s.add_parser("ops", help="点击/填文本/发命令（需桥已启动；仅 MVPlatform/PCPlatform/VirQt）")
    p.add_argument("--op", required=True, choices=uiops.CLIENT_OPS)
    p.add_argument("--process", default="")
    p.add_argument("--handle", type=int)
    p.add_argument("--command", type=int, help="WM_COMMAND id")
    p.add_argument("--control-id", type=int)
    p.add_argument("--text")
    p.add_argument("--x", type=float)
    p.add_argument("--y", type=float)
    p.add_argument("--bm", action="store_true", help="用 BM_CLICK（对话框按钮更可靠）")
    p.add_argument("--filename")
    p.set_defaults(handler=_ui_ops)


def _ui_ops(args) -> int:
    return uiops.ui_op(args.op, args.process, args.handle, args.command, args.control_id,
                       args.text, args.x, args.y, args.bm, args.filename)


def _add_window_alias(sub) -> None:
    g = sub.add_parser("window", help="等价于 `mvpcli ui window`（只读侦查）")
    g.add_argument("action", choices=uiops.WINDOW_ACTIONS)
    g.add_argument("--process", default="")
    g.add_argument("--out", default="")
    g.set_defaults(handler=lambda a: uiops.window_tools(a.action, a.process, a.out))


def _status_all(args) -> int:
    rows = [procs.status(k) for k in paths.APPS]
    if args.json:
        _out(rows)
        return 0
    print("%s %s %s %s" % (pad("标识", 9), pad("程序", 24), pad("状态", 18), "可执行文件"))
    print("-" * 78)
    running = 0
    for d in rows:
        state = ("运行中 " + ",".join(map(str, d["pids"]))) if d["running"] else "未运行"
        running += 1 if d["running"] else 0
        print("%s %s %s %s" % (pad(d["app"], 9), pad(d["label"], 24), pad(state, 18), d["exe"]))
    print("-" * 78)
    print("运行中 %d / %d" % (running, len(rows)))
    holders = projectops.holder_names()
    print("工程持有进程: %s" % (", ".join(sorted(set(holders))) if holders else "无"))
    print("\n细分命令: mvpcli <mvp|pcp|qapp> <回车看子命令>")
    return 0


def _about(args) -> int:
    print("VisionCLI %s" % __version__)
    print("  BIN    = %s" % paths.BIN)
    print("  ROOT   = %s" % paths.ROOT)
    print("  工程   = %s" % paths.PROJECT_DIR)
    print("  日志   = %s" % paths.LOG_DIR)
    print("  备份   = %s" % paths.BACKUP_DIR)
    print("  Python = %s" % sys.version.split()[0])
    print("三个主软件: " + ", ".join(paths.PRIMARY))
    print("层级: 文件级(不启动软件) / 协议级(HTTP,JSON,cfg) / 点窗口(需管理员桥)")
    print("硬性规则: 改工程前必须确认 MVPlatform 已关闭；每次写入前先备份（AGENTS.md §3）。")
    return 0


# ---------------------------------------------------------------- 组装
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mvpcli",
        description="MVP / PCP / QApp 三个软件的统一命令行封装",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n"
               "  mvpcli status | mvpcli project list | mvpcli log show --errors -n 30\n"
               "  mvpcli mvp comp list test          组件实例（含画布/工具链标记）\n"
               "  mvpcli mvp tool list test          检测器挂了哪些工具\n"
               "  mvpcli mvp link list class2        属性链接现状\n"
               "  mvpcli mvp script test Com_dll\\demo_com.c   C 脚本离线跑\n"
               "  mvpcli pcp board list              板卡 35 个端口\n"
               "  mvpcli pcp check test_my           IOAddress 离线交叉校验\n"
               "  mvpcli qapp ui check demo800_600   界面完整性\n"
               "  mvpcli qapp sim get-attr 组件名-1.属性名\n"
               "  mvpcli mvp run open test           点窗口（先 ui bridge-start）\n")
    p.add_argument("--version", action="version", version="VisionCLI " + __version__)
    sub = p.add_subparsers(dest="group", required=True)

    for key in paths.APPS:
        g = sub.add_parser(key, help=APPS_DOC[key])
        s = g.add_subparsers(dest="cmd2", required=True)
        _add_lifecycle(s, key)
        if paths.APPS[key].get("cfg"):
            _add_cfg(s, key)
        if key == "mvp":
            _add_mvp(s)
        elif key == "pcp":
            _add_pcp(s)
        elif key == "qapp":
            _add_qapp(s)
        g.set_defaults(app=key)

    st = sub.add_parser("status", help="全部程序状态 + 工程持有进程")
    st.add_argument("--json", action="store_true")
    st.set_defaults(handler=_status_all)

    _add_project(sub)
    _add_log(sub)
    _add_ui(sub)
    _add_window_alias(sub)
    sub.add_parser("about", help="显示路径与版本").set_defaults(handler=_about)
    return p


def main(argv: list[str] | None = None) -> int:
    # 控制台按本地编码输出（日志源是 GBK，终端 GBK，直接打印不乱码）；
    # 重定向到管道/文件时改用 UTF-8，避免下游看到 mojibake。
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    args = build_parser().parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        build_parser().print_help()
        return 2
    try:
        return int(handler(args) or 0)
    except SystemExit as e:
        code = e.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        sys.stdout.flush()          # 否则管道/重定向下 stderr 会先于 stdout 出现，顺序乱
        print(code, file=sys.stderr)
        sys.stderr.flush()
        return 1
    except KeyboardInterrupt:
        print("\n已中断")
        return 130
