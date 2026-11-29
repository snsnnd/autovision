# -*- coding: utf-8 -*-
"""VisionCLI 命令行入口。

结构：**每个软件自带一整套子命令**，顶层只留跨软件的公共能力。

    mvpcli status | about | log ... | project ... | ui ... | window ...
    mvpcli mvp   start|stop|status|cfg|comp|tool|route|link|lib|files|script|stat|attr|backend|run
    mvpcli pcp   start|stop|status|board|flash|desc|check|sh
    mvpcli qapp  start|stop|status|cfg|clone|diff|ui|script|sim|api|doc|pylib
    mvpcli console / virpcp / sim   start|stop|status (+ virpcp cfg)

层级约定：
  文件级（不启动软件）  project / mvp comp,tool,route,link,lib,files / pcp board,desc,check / qapp ui,script
  协议级（要进程在跑）  mvp attr(HTTP) / qapp sim(JSON) / cfg(改完需重启)
  点窗口（要管理员桥）  mvp run / ui ops —— 每条都会显式提示需 UAC
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from pathlib import Path

from . import (__version__, acceptops, acpops, attrops, backendops, catalog, cfgio, doctor, editops, elevate, errors,
               flashops, logops, monitorops, mvpops, nativeops, paths, pcpops, persistops, procs, projectops,
               qappops, resourceops, snapops, stateops, taskgate, uiops)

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


def _do_start_text(args) -> int:
    key = args.app
    if key == "mvp" and getattr(args, "project", None):
        # 实测：StartProject 自动加载会把工程开两遍并停在空壳；
        # 正确流程是空配置启动 → 登录确定 → 文件→打开。
        # 该专用流程不会经过 _plan_cfg，因此不能静默接受 --autorun。
        if getattr(args, "autorun", False):
            print("错误: mvp start --project 使用手工打开流程，不支持 --autorun；"
                  "请改用 --run，或单独执行 mvp cfg set AutoRun=true。", file=sys.stderr)
            return 2
        return mvpops.start_project(args.project, getattr(args, "run", False),
                                    args.args or [], args.dry_run)
    if args.project or args.autorun:
        if args.dry_run:
            print("DRY-RUN 将写 cfg: %s" % _plan_cfg(key, args))
            return procs.start(key, args.args or [], dry_run=True)
        pairs = _plan_cfg(key, args)
        if pairs:
            cfgio.set_values(key, pairs, apply=True)
    before = procs.log_size()
    rc = procs.start(key, args.args or [], dry_run=args.dry_run)
    if rc == 0 and not args.dry_run:
        phase, d = procs.verify_start(key, getattr(args, "project", None), log_before=before)
        tip = {"loaded": "工程已加载", "running": "进程在跑，工程归属未确认",
               "no_window": "进程在跑但还没有可见窗口（可能仍在登录/加载）",
               "crashed": "平台崩溃（Minidump/错误框）", "failed": "进程未存活"}[phase]
        print("启动校验: %s（%s；pid=%s；日志 %+d 字节）"
              % (phase, tip, ",".join(map(str, d.get("pids", []))) or "-",
                 d.get("log_delta", 0)))
        if d.get("crash_dialogs"):
            print("  崩溃窗口: %s" % "; ".join(d["crash_dialogs"]))
        if d.get("titles"):
            print("  窗口: %s" % "; ".join(d["titles"][:3]))
        if phase in ("failed", "crashed"):
            return 5
        if phase != "loaded":
            print("  提示: 无 WebApi 时无法确认工程树；用 `mvpcli mvp state` 或看窗口标题复核。")
        if getattr(args, "run", False):
            print("--run 需要同时给 --project（由它决定打开哪个工程）。")
            return 2
    return rc


def _do_start(args) -> int:
    """生命周期启动入口；--json 时把人类输出收拢成单个机器可读对象。"""
    if not getattr(args, "json", False):
        return _do_start_text(args)
    stdout, stderr = io.StringIO(), io.StringIO()
    rc = 5
    error = ""
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = _do_start_text(args)
    except SystemExit as exc:
        value = exc.code
        rc = value if isinstance(value, int) else 5
        error = str(value) if not isinstance(value, int) else ""
    payload = {
        "ok": rc == 0,
        "returncode": rc,
        "app": args.app,
        "project": getattr(args, "project", None),
        "run": bool(getattr(args, "run", False)),
        "dry_run": bool(getattr(args, "dry_run", False)),
        "stdout": stdout.getvalue(),
        "stderr": stderr.getvalue(),
    }
    if error:
        payload["error"] = error
    _out(payload)
    return rc


def _do_stop(args) -> int:
    # 工程名要在窗口还活着时读：停掉之后就只剩 PID 了
    project = None
    if args.app == "mvp" and not getattr(args, "no_persist", False):
        try:
            project = stateops._project_name()
        except Exception:      # 标题读不到不影响停止本身
            project = None
    rc = procs.stop(args.app, force=args.force, timeout=args.timeout,
                    save=getattr(args, "save", None))
    if (rc == 0 and project and not args.force and not getattr(args, "no_persist", False)
            and persistops.has_pending(project)):
        print("\n# 检测到 attr set --persist 记录的运行时参数，开始回写工程 XML")
        return persistops.apply_pending(project, apply=True)
    return rc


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
    return (0 if d["running"] else 1) if getattr(args, "check", False) else 0


def _add_lifecycle(s, key: str) -> None:
    p = s.add_parser("start", help="启动该程序（按其所在目录为工作目录）")
    p.add_argument("--project", help="启动前把 StartProject 写进 cfg（要求程序当前未运行）")
    p.add_argument("--autorun", action="store_true", help="同时置 AutoRun=true")
    if key == "mvp":
        p.add_argument("--run", action="store_true",
                       help="工程加载后自动点工具栏“启动”，并按日志校验是否真的跑起来")
    p.add_argument("--dry-run", action="store_true", help="只打印命令/计划，不执行")
    p.add_argument("--json", action="store_true", help="输出单个机器可读 JSON 对象")
    p.add_argument("--args", nargs=argparse.REMAINDER, help="透传额外参数")
    p.set_defaults(handler=_do_start)

    p = s.add_parser("stop", help="优雅关闭（给窗口发 WM_CLOSE）")
    p.add_argument("--force", action="store_true", help="超时后强制结束（须用户明确授权）")
    p.add_argument("--timeout", type=float, default=procs.WAIT_EXIT_S)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--save", dest="save", action="store_true", default=None,
                   help="退出确认框（是否保存当前工程的修改?）点“是”")
    g.add_argument("--discard", dest="save", action="store_false",
                   help="退出确认框点“否”，放弃修改（避免 60s 超时）")
    if key == "mvp":
        p.add_argument("--no-persist", action="store_true",
                       help="本次退出不读取/应用待回写计划；临时改参验证配合 --discard")
    p.set_defaults(handler=_do_stop)

    p = s.add_parser("status", help="运行状态")
    p.add_argument("--json", action="store_true")
    p.add_argument("--check", action="store_true",
                   help="未运行返回 1（脚本门禁用；默认查询本身成功即 0）")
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
    p = s.add_parser("backend", help="后端接口清单、静态探针和实验性 Native 只读调用")
    b = p.add_subparsers(dest="backend_cmd", required=True)
    q = b.add_parser("inventory", help="汇总 SDK、命令数量、ABI、运行验证和覆盖统计")
    q.add_argument("--file", help="接口清单 JSON；默认 VisionCLI/MVP_Backend_Interfaces.json")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: backendops.inventory(a.json, a.file))
    q = b.add_parser("commands", help="列出已知组件子命令及当前 CLI 覆盖")
    q.add_argument("--file", help="接口清单 JSON；默认 VisionCLI/MVP_Backend_Interfaces.json")
    q.add_argument("--gaps", action="store_true", help="只显示尚未完整封装的命令")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: backendops.commands(a.json, a.file, a.gaps))
    q = b.add_parser("gaps", help="报告 Native SDK 和组件命令缺口（不调用 DLL）")
    q.add_argument("--file", help="接口清单 JSON；默认 VisionCLI/MVP_Backend_Interfaces.json")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: backendops.gaps(a.json, a.file))

    q = b.add_parser("probe", help="检查本机 Native DLL 文件和导出（不加载、不调用）")
    q.add_argument("--file", help="接口清单 JSON；默认 VisionCLI/MVP_Backend_Interfaces.json")
    q.add_argument("--dll", help="只检查指定 DLL 名称，例如 MVP_BaseLib.dll")
    q.add_argument("--json", action="store_true")
    q.add_argument("--check", action="store_true", help="缺失/部分匹配时返回 4，作为门禁使用")
    q.set_defaults(handler=lambda a: backendops.probe(a.json, a.file, a.dll, a.check))

    q = b.add_parser("native", help="实验性 Native 只读探针（默认不调用）")
    n = q.add_subparsers(dest="native_cmd", required=True)
    r = n.add_parser("local-flag", help="显式调用 MVP_GetLocalFlag，不初始化工程")
    r.add_argument("--file", help="接口清单 JSON；默认 VisionCLI/MVP_Backend_Interfaces.json")
    r.add_argument("--dll", help="只调用指定 DLL 名称")
    r.add_argument("--call", action="store_true", help="确认执行实验性 Native 调用")
    r.add_argument("--json", action="store_true")
    r.set_defaults(handler=lambda a: nativeops.local_flag(a.json, a.file, a.dll, a.call))

    r = n.add_parser("initial", help="显式尝试 MVP_Initial，并在成功后调用 MVP_Clear")
    r.add_argument("--file", help="接口清单 JSON；默认 VisionCLI/MVP_Backend_Interfaces.json")
    r.add_argument("--dll", help="只调用指定 DLL 名称")
    r.add_argument("--call", action="store_true", help="确认执行实验性 Native 初始化")
    endpoint = r.add_mutually_exclusive_group()
    endpoint.add_argument("--local", action="store_true", help="连接本地 MVP 后端")
    endpoint.add_argument("--server", help="连接远程 MVP 地址")
    r.add_argument("--check-local-flag", action="store_true",
                   help="初始化后在同一会话调用 MVP_GetLocalFlag")
    r.add_argument("--tree", action="store_true",
                   help="初始化后读取并复制 MVP_GetComponentTree 的 MSG_HEAD")
    r.add_argument("--project", help="在 Native 会话中设置组件管理器.当前工程（只读加载副本）")
    r.add_argument("--licence-path", help="显式调用 MVP_InitialLicence 的许可证目录")
    r.add_argument("--json", action="store_true")
    r.set_defaults(handler=lambda a: nativeops.initial(
        a.json, a.file, a.dll, a.call, a.local, a.server,
        a.check_local_flag, a.tree, a.project, a.licence_path))

    p = s.add_parser("batch", help="按 JSON 计划批量改工程（set / tool / link / slot）")
    p.add_argument("name", help="工程名")
    p.add_argument("file", help='计划文件: [{"op":"set","key":"组件-1.属性","value":"x"}, ...]')
    p.add_argument("--apply", action="store_true", help="真正写入（否则逐条预览）")
    p.add_argument("--keep-going", action="store_true", help="某条失败后继续执行后面的")
    p.add_argument("--rollback-on-error", action="store_true",
                   help="有失败时把工程 XML 回滚到执行前（写前会再备份一次当前状态）")
    p.set_defaults(handler=lambda a: mvpops.batch_ops(a.name, a.file, a.apply,
                                                      a.keep_going, a.rollback_on_error))

    p = s.add_parser("state", help="全局状态汇总（进程/工程/WebApi/最近错误，agent 入口）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: stateops.state(a.json))

    p = s.add_parser("host", help="真实 MVPlatform 宿主验收（只读）")
    h = p.add_subparsers(dest="host_cmd", required=True)
    q = h.add_parser("verify", help="确认进程、工程身份、WebApi 和组件树")
    q.add_argument("--project", help="期望的工程名；不填则只检查当前宿主")
    q.add_argument("--allow-empty", action="store_true",
                   help="允许组件树为空（适用于空工程，不代表链路已验证）")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: stateops.host_verify(
        a.project, not a.allow_empty, a.json))

    p = s.add_parser("validate", help="校验工程（同 project validate，别名）")
    p.add_argument("name", nargs="?", help="工程名（默认全部）")
    p.add_argument("--json", action="store_true")
    p.add_argument("--strict", action="store_true", help="追加注册、工具归属及路由/画布一致性检查")
    p.set_defaults(handler=_project_validate)

    p = s.add_parser("resources", help="只读检查已知库/图像/脚本/描述文件的显式资源依赖")
    p.add_argument("name", help="工程名")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: resourceops.check(a.name, a.json))

    p = s.add_parser("accept", help="按样本计划逐图验收单相机完整链路（默认离线预览）")
    p.add_argument("name", help="已搭建的工程名")
    p.add_argument("--plan", required=True, help="版本1的逐图验收JSON计划")
    p.add_argument("--apply", action="store_true", help="确认在线工程身份后启用工程和采集，结束停止采集")
    p.add_argument("--timeout", type=float, default=15.0, help="等待运行和全部样本完成的总秒数")
    p.add_argument("--out", help="新建证据JSON文件，已存在则拒绝；默认保存到工程output目录")
    p.add_argument("--url")
    p.add_argument("--port", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: acceptops.run(
        a.name, a.plan, _attr_base(a), a.apply, a.timeout, a.out, a.json))

    p = s.add_parser("cat", help="组件目录：可安装的组件类型与默认属性")
    c = p.add_subparsers(dest="cat_cmd", required=True)
    q = c.add_parser("list", help="列出可添加组件；--detail 查看完整历史扫描")
    q.add_argument("--kind", choices=["factory", "script", "used", "global"])
    q.add_argument("--detail", action="store_true",
                   help="显示历史项目/实例/属性等完整扫描字段；默认只显示可添加类型")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: catalog.list_cat(a.json, a.kind, a.detail))
    q = c.add_parser("show", help="查看某组件类型的属性/槽位/来源")
    q.add_argument("name")
    q.add_argument("--runtime", action="store_true",
                   help="附带平台上指定实例的类型/范围（需要 WebApi 在跑）")
    q.add_argument("--instance", help="--runtime 时指定真实实例，多个历史实例时必填")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: catalog.show_cat(a.name, a.json, a.runtime, a.instance))
    q = c.add_parser("live", help="读取当前 WebApi 实例和版本属性（只读）")
    q.add_argument("--url", help="WebApi base URL；不填则自动发现")
    q.add_argument("--limit", type=int, default=0,
                   help="最多查询多少个实例，0=全部（实例多时建议限制）")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: catalog.live(a.json, a.url, a.limit))

    p = s.add_parser("snap", help="一次取“图 + 关键指标”，用于验证一次运行结果")
    p.add_argument("comp", help="组件名，如 图像检测器-3；配合 --tool 时给工具名")
    p.add_argument("--attrs", help="指定指标，逗号分隔；空字符串不读指标，缺失/无返回时返回4")
    p.add_argument("--image", help="指定图像属性名；取不到该属性的图像时返回4，不换其他属性")
    p.add_argument("--out", help="图像保存路径；指定后必须取得图像，否则返回4")
    p.add_argument("--wait", type=float, default=0.0,
                   help="等待逐帧计数增长的有限非负秒数；不能证明同步时返回4")
    p.add_argument("--fmt", default="jpg", choices=["jpg", "MONO8", "ABGR32", "BGR24"])
    p.add_argument("--png", action="store_true",
                   help="优先尝试原始像素转无损 PNG；平台不支持时明确回退有损 JPG")
    p.add_argument("--tool", action="store_true",
                   help="按工具取结果图：只尝试已知图像属性名，不做模糊探测")
    p.add_argument("--sync-comp",
                   help="以另一组件的逐帧计数同步，优先用检测完成计数，如 检测结果综合-4")
    p.add_argument("--url")
    p.add_argument("--port", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: snapops.snap(
        a.comp,
        [x.strip() for x in a.attrs.split(",") if x.strip()] if a.attrs is not None else None,
        a.image, a.out, a.wait, a.fmt, a.json, _attr_base(a), tool=a.tool,
        png=a.png, sync_comp=a.sync_comp))

    p = s.add_parser("comp", help="组件实例：列表/详情/读写属性/新增/删除/移动")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="顶层组件 + 画布/工具链/连线标记")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: mvpops.comp_list(a.name))
    q = t.add_parser("info", help="单个组件的全部属性与槽位")
    q.add_argument("name")
    q.add_argument("comp")
    q.add_argument("--runtime", action="store_true",
                   help="附带当前宿主真实属性、类型和值（需要 WebApi 在运行）")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: mvpops.comp_info(a.name, a.comp, a.runtime, a.json))
    q = t.add_parser("get", help="读属性: comp get <工程> <组件.属性>")
    q.add_argument("name")
    q.add_argument("key")
    q.set_defaults(handler=lambda a: mvpops.comp_get(a.name, a.key))
    q = t.add_parser("set", help="写属性（预览不落盘）；--pairs 可一次写多对")
    q.add_argument("name")
    q.add_argument("key", help="组件.属性（用 --pairs 时可省略）", nargs="?")
    q.add_argument("value", nargs="?")
    q.add_argument("--pairs", nargs="+", metavar="组件.属性=值",
                   help="一次写多对：只备份一次、落盘一次")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=_comp_set)
    q = t.add_parser("add", help="新增组件（复制现有实例；可跨工程复制）")
    q.add_argument("name")
    q.add_argument("type", help="组件类型，如 图像检测器")
    q.add_argument("--as", dest="as_name", help="新实例名（默认 类型-<最小空闲编号>）")
    q.add_argument("--from", dest="src", help="复制哪个实例做模板")
    q.add_argument("--from-project", help="从另一个工程复制实例（目标缺工厂块时会一并带过来）")
    g = q.add_mutually_exclusive_group()
    g.add_argument("--canvas", dest="canvas", action="store_true", default=None,
                   help="强制登记到 工程界面的组件")
    g.add_argument("--no-canvas", dest="canvas", action="store_false",
                   help="不登记到画布（工具/服务类默认如此）")
    q.add_argument("--runtime-check", action="store_true",
                   help="写入前用当前 WebApi 同类型实例校验属性 schema（只读预检）")
    q.add_argument("--auto-tools", action="store_true",
                   help="自动复制模板检测器引用但目标缺失的工具，并重写工具列表")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: editops.comp_add(a.name, a.type, a.as_name, a.src, a.apply,
                                                      from_project=a.from_project,
                                                      canvas=a.canvas,
                                                      runtime_check=a.runtime_check,
                                                      auto_tools=a.auto_tools))
    q = t.add_parser("del", help="删除组件（预览不落盘）")
    q.add_argument("name")
    q.add_argument("comp")
    q.add_argument("--apply", action="store_true")
    q.add_argument("--force", action="store_true", help="存在悬空引用时仍然删除")
    q.set_defaults(handler=lambda a: editops.comp_del(a.name, a.comp, a.apply, a.force))
    q = t.add_parser("move", help="改组件画布坐标（区域位置）")
    q.add_argument("name")
    q.add_argument("comp")
    q.add_argument("--x", type=int)
    q.add_argument("--y", type=int)
    q.add_argument("--w", type=int)
    q.add_argument("--h", type=int)
    q.add_argument("--rect", help='整串覆盖，如 "(10,20),(300,200)"')
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: editops.comp_move(
        a.name, a.comp, a.x, a.y, a.w, a.h, a.rect, a.apply))

    p = s.add_parser("autostart", help="一步配置开机自启（cfg 的 StartProject/AutoRun + 启动服务）")
    p.add_argument("name")
    p.add_argument("--port", type=int)
    p.add_argument("--off", action="store_true", help="取消自启")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(handler=lambda a: mvpops.autostart(a.name, a.port, a.off, a.apply))

    p = s.add_parser("webapi", help="WebApi 服务开关（写进工程，加载即生效）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("on", help="写入 启动服务=true（可同时改端口）")
    q.add_argument("name")
    q.add_argument("--port", type=int)
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: mvpops.webapi_set(a.name, True, a.port, a.apply))
    q = t.add_parser("off", help="写入 启动服务=false")
    q.add_argument("name")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: mvpops.webapi_set(a.name, False, None, a.apply))
    q = t.add_parser("status", help="工程配置 + 运行态")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: mvpops.webapi_status(a.name))

    p = s.add_parser("tool", help="检测器工具链（图像处理对象列表挂载的工具）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="按检测器分组列出工具")
    q.add_argument("name")
    q.add_argument("--insp", help="只看某个检测器")
    q.set_defaults(handler=lambda a: mvpops.tool_list(a.name, a.insp))
    q = t.add_parser("info", help="某个工具的参数")
    q.add_argument("name")
    q.add_argument("tool")
    q.add_argument("--runtime", action="store_true",
                   help="附带平台上该实例的类型/范围（需要 WebApi 在跑）")
    q.set_defaults(handler=lambda a: mvpops.tool_info(a.name, a.tool, a.runtime))
    q = t.add_parser("set", help="改工具参数: tool set <工程> <工具名.属性> <值>")
    q.add_argument("name")
    q.add_argument("key", help="工具名.属性名；批量模式（--all/--select）时只写属性名")
    q.add_argument("value")
    q.add_argument("--select", metavar="正则", help="按工具名正则批量设置（key 只写属性名）")
    q.add_argument("--all", dest="all_tools", action="store_true",
                   help="给所有已挂载到检测器的工具设置同一个属性")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: mvpops.tool_set(a.name, a.key, a.value, a.apply,
                                                    select=a.select, all_tools=a.all_tools))
    q = t.add_parser("move", help="调整工具在检测器 图像处理对象列表 里的顺序")
    q.add_argument("name")
    q.add_argument("insp", help="检测器，如 图像检测器-11")
    q.add_argument("tool", help="工具实例名，如 边缘测量工具-30")
    q.add_argument("pos", help="1-based 序号，或 up/down/first/last")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: mvpops.tool_move(a.name, a.insp, a.tool, a.pos, a.apply))
    q = t.add_parser("add", help="给检测器挂工具（复制现有工具实例）")
    q.add_argument("name")
    q.add_argument("detector")
    q.add_argument("type", help="工具类型，如 圆查找工具")
    q.add_argument("--as", dest="as_name")
    q.add_argument("--from", dest="src")
    q.add_argument("--from-project",
                   help="目标工程还没有该工具时，从源工程复制工厂块+模板实例（一步挂载）")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: editops.tool_add(
        a.name, a.detector, a.type, a.as_name, a.src, a.apply, from_project=a.from_project))
    q = t.add_parser("del", help="从检测器摘除工具（--purge 同时删组件）")
    q.add_argument("name")
    q.add_argument("detector")
    q.add_argument("tool")
    q.add_argument("--purge", action="store_true")
    q.add_argument("--force", action="store_true")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: editops.tool_del(
        a.name, a.detector, a.tool, a.purge, a.apply, a.force))

    p = s.add_parser("slot", help="共享槽位（检测器等组件的子块）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出某组件的槽位")
    q.add_argument("name")
    q.add_argument("comp")
    q.set_defaults(handler=lambda a: editops.slot_list(a.name, a.comp))
    q = t.add_parser("add", help="新增槽位（复制现有槽位）")
    q.add_argument("name")
    q.add_argument("comp")
    q.add_argument("--from", dest="src")
    q.add_argument("--as", dest="as_name")
    q.add_argument("--keep-route", action="store_true")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: editops.slot_add(
        a.name, a.comp, a.src, a.as_name, a.keep_route, a.apply))
    q = t.add_parser("del", help="删除槽位")
    q.add_argument("name")
    q.add_argument("comp")
    q.add_argument("slot")
    q.add_argument("--force", action="store_true")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: editops.slot_del(a.name, a.comp, a.slot, a.apply, a.force))

    p = s.add_parser("route", help="槽位连线（真实路由 = 发送槽的接收槽位列表）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出全部发送槽路由")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: mvpops.route_list(a.name))
    q = t.add_parser("set", help="改一个发送槽的接收端: route set <工程> [组件:]发送槽 <组件:槽;...>")
    q.add_argument("name")
    q.add_argument("slot")
    q.add_argument("endpoints", nargs="?", help="接收端列表，如 检测结果综合-4:检测结果接收槽位02;")
    q.add_argument("--create", action="store_true",
                   help="发送槽没有 接收槽位列表 时补建（只补数据路由）")
    q.add_argument("--clear", action="store_true", help="清空该发送槽的全部接收端（等价于传空列表）")
    q.add_argument("--line", action="store_true", help="同步全部接收端的画布线；新线需 --points")
    q.add_argument("--points", action="append", help='已核实的正交线坐标，如 "2,(112,277),(202,277),"；按接收端顺序重复')
    q.add_argument("--from-project", help="目标缺少连线工厂时，从此工程复制工厂并清空原登记")
    q.add_argument("--type", default="1",
                   help="连线槽位类型码：1 图像(默认) / 2 触发 / 3 整型 / 4 字符串 / 6 布尔 / 10 内存块")
    q.add_argument("--apply", action="store_true")
    q.add_argument("--json", action="store_true",
                   help="输出单个机器可读的路由变更结果")
    q.set_defaults(handler=_route_set)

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
    q = t.add_parser("check", help="槽位连线自检：组件存在 / 对象登记 / 类型码")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: mvpops.link_check(a.name))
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
    q.add_argument("--project", help="从工程加载脚本组件与其 工具列表 的属性（显式 --attr 优先）")
    q.add_argument("--timeout", type=float, default=60.0)
    q.set_defaults(handler=lambda a: mvpops.script_test(a.file, a.attr, a.timeout,
                                                        project=a.project))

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
    q = t.add_parser("open", help="打开工程：ID_FILE_OPEN → 填文件名 → 点确定")
    q.add_argument("name")
    q.add_argument("--handle", type=int, help="文件对话框句柄（不给则自动找）")
    q.add_argument("--title", default="打开", help="按标题找对话框（默认“打开”）")
    q.add_argument("--no-submit", action="store_true",
                   help="只打开对话框并列出控件，不填文件名/不提交")
    q.set_defaults(handler=lambda a: mvpops.open_project(a.name, not a.no_submit)
                   if not a.handle else mvpops.run_open(a.name, a.handle, a.title))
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
def _attr_base(a):
    """--url 优先；其次 --port；都不给则运行时探测。"""
    if getattr(a, "url", None):
        return a.url
    if getattr(a, "port", None):
        return attrops.base_of(a.port)
    return None


def _add_attr(s) -> None:
    p = s.add_parser("attr", help="Web 属性接口（WebApi服务 组件启动后可用，HTTP/mvp/*）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("discover", help="探测 MVPlatform 监听的 WebApi base")
    q.add_argument("--port", type=int, help="跳过探测，直接用该端口")
    q.add_argument("--timeout", type=float, default=1.2)
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: _do_discover(a))
    q = t.add_parser("components", help="只读列出组件")
    q.add_argument("--url")
    q.add_argument("--port", type=int)
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: attrops.components(_attr_base(a), a.json))
    q = t.add_parser("info", help="只读查看某组件属性清单")
    q.add_argument("comp")
    q.add_argument("--url")
    q.add_argument("--port", type=int)
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: attrops.component_info(_attr_base(a), a.comp, a.json))
    q = t.add_parser("get", help="读属性: attr get 组件.属性 ...")
    q.add_argument("attrs", nargs="+")
    q.add_argument("--url")
    q.add_argument("--port", type=int)
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: attrops.get_attrs(_attr_base(a), a.attrs, a.json))
    q = t.add_parser("set", help="写属性: attr set 组件.属性=值 ...（--select 可批量）")
    q.add_argument("pairs", nargs="+")
    q.add_argument("--select", metavar="正则",
                   help="按组件名正则批量写：属性=值 ...（不要组件前缀）")
    q.add_argument("--persist", action="store_true",
                   help="把写入记成待回写计划，停平台后自动写入工程 XML")
    q.add_argument("--project", help="--persist 时记录到哪个工程（默认按窗口标题推断）")
    q.add_argument("--url")
    q.add_argument("--port", type=int)
    q.add_argument("--json", action="store_true",
                   help="输出写入、服务端响应和读回一致性证据")
    q.add_argument("--strict", action="store_true",
                   help="先按当前 WebApi 返回的 type/range 做严格预检")
    q.set_defaults(handler=_attr_set)
    q = t.add_parser("plan", help="待回写计划：运行时改参 → 停平台后写进 XML")
    pt = q.add_subparsers(dest="plan_cmd", required=True)
    r = pt.add_parser("show", help="查看待回写内容（不给 --project 时列出全部工程）")
    r.add_argument("--project")
    r.set_defaults(handler=_attr_plan)
    r = pt.add_parser("apply", help="把待回写内容写进工程 XML")
    r.add_argument("--project")
    r.add_argument("--apply", action="store_true", help="执行写入（否则仅预览）")
    r.set_defaults(handler=_attr_plan)
    r = pt.add_parser("clear", help="清空待回写计划")
    r.add_argument("--project")
    r.add_argument("--apply", action="store_true")
    r.set_defaults(handler=_attr_plan)
    r = pt.add_parser("export", help="导出成 `mvp batch` 计划文件")
    r.add_argument("file")
    r.add_argument("--project")
    r.set_defaults(handler=_attr_plan)
    q = t.add_parser("image", help="取检测器图像: attr image 图像检测器-3.输出图像")
    q.add_argument("attrs", nargs="+")
    q.add_argument("--fmt", default="jpg", choices=["jpg", "MONO8", "ABGR32", "BGR24"])
    q.add_argument("--out", help="只取一张时的输出文件；默认落到 .screenshots/")
    q.add_argument("--url")
    q.add_argument("--port", type=int)
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: attrops.image(_attr_base(a), a.attrs, a.fmt, a.out, a.json))
    q = t.add_parser("wait", help="等一个属性变化（等本帧处理完再读数）")
    q.add_argument("key", help="组件.属性，如 图像检测器-3.处理帧数")
    q.add_argument("--timeout", type=float, default=5.0)
    q.add_argument("--interval", type=float, default=0.15)
    q.add_argument("--url")
    q.add_argument("--port", type=int)
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: attrops.wait_attribute(
        _attr_base(a), a.key, a.timeout, a.interval, a.json))
    q = t.add_parser("cmd", help='通用命令通道: attr cmd \'{"cmd":"test","params":{}}\'')
    q.add_argument("cmd")
    q.add_argument("--url")
    q.add_argument("--port", type=int)
    q.set_defaults(handler=lambda a: attrops.cmd_exec(_attr_base(a), a.cmd))


def _do_discover(args) -> int:
    base = attrops.discover(timeout=args.timeout, ports=[args.port] if args.port else None,
                            as_json=args.json)
    if not args.json:
        print(base)
    return 0


def _project_stem(name: str | None) -> str | None:
    if not name:
        return None
    return name[:-4] if name.lower().endswith(".xml") else name


def _attr_set(args) -> int:
    """WebApi 属性写入入口；统一处理 URL、严格预检和持久化计划。"""
    persist_project = None
    if args.persist:
        persist_project = _project_stem(args.project)
        if not persist_project:
            try:
                persist_project = _project_stem(stateops._project_name())
            except Exception:
                persist_project = None
        if not persist_project:
            raise SystemExit("--persist 需要工程名；请加 --project <工程名>")
    return attrops.set_attrs(
        _attr_base(args), args.pairs, select=args.select,
        persist_project=persist_project, as_json=args.json,
        strict=args.strict)


def _comp_set(args) -> int:
    """comp set <工程> <组件.属性> <值>  或  comp set <工程> --pairs a.b=1 c.d=2。"""
    if args.pairs:
        if args.key or args.value:
            raise SystemExit("--pairs 与位置参数不要混用")
        pairs = []
        for p in args.pairs:
            key, sep, val = p.partition("=")
            if not sep or not key:
                raise SystemExit("格式应为 组件.属性=值，收到: %s" % p)
            pairs.append((key, val))
        return projectops.set_many(args.name, pairs, apply=args.apply)
    if not args.key or args.value is None:
        raise SystemExit("用法: comp set <工程> <组件.属性> <值> "
                         "或 comp set <工程> --pairs 组件.属性=值 ...")
    return mvpops.comp_set(args.name, args.key, args.value, args.apply)


def _route_set(args) -> int:
    """路由写入入口；JSON 模式收拢预览/失败文本为单个对象。"""
    kwargs = dict(create=args.create, line=args.line, slot_type=args.type,
                  clear=args.clear, line_points=args.points,
                  from_project=args.from_project)
    if not getattr(args, "json", False):
        return mvpops.route_set(args.name, args.slot, args.endpoints,
                                args.apply, **kwargs)
    output, stderr = io.StringIO(), io.StringIO()
    payload = {
        "operation": "route_set",
        "project": args.name,
        "slot": args.slot,
        "endpoints": args.endpoints,
        "apply": bool(args.apply),
        "clear": bool(args.clear),
    }
    error = None
    try:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(stderr):
            rc = mvpops.route_set(args.name, args.slot, args.endpoints,
                                  args.apply, **kwargs)
    except (errors.RuntimeFailure, OSError) as exc:
        rc, error = 5, str(exc)
    except SystemExit as exc:
        # protected_write 用 SystemExit(3) 表达占用冲突，不能改成校验失败 4。
        rc = exc.code if isinstance(exc.code, int) else 4
        if rc:
            error = str(exc.code) if not isinstance(exc.code, int) else None
    payload.update(ok=rc == 0, returncode=rc)
    if rc:
        phase = {2: "parse", 3: "conflict", 4: "validation", 5: "runtime"}.get(rc, "validation")
        payload.update(phase=phase, error=error or stderr.getvalue().strip()
                       or output.getvalue().strip() or "路由变更失败（退出码 %s）" % rc)
    if output.getvalue():
        payload["output"] = output.getvalue()
    if stderr.getvalue():
        payload["stderr"] = stderr.getvalue()
    _out(payload)
    return rc


def _attr_plan(args) -> int:
    name = _project_stem(getattr(args, "project", None))
    if args.plan_cmd == "show":
        return persistops.show(name)
    if not name:
        name = _project_stem(stateops._project_name())
    if not name:
        raise SystemExit("无法从窗口标题确定工程名；请加 --project <工程名>")
    if args.plan_cmd == "apply":
        return persistops.apply_pending(name, apply=args.apply)
    if args.plan_cmd == "clear":
        if not args.apply:
            print("预览：将清空 %s 的待回写计划（加 --apply 执行）" % name)
            return 0
        return persistops.clear(name)
    return persistops.export(name, args.file)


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
    p = s.add_parser("clone", help="复刻模板工程（XML + 附属目录，剔除缓存/备份）")
    p.add_argument("name", help="新工程名")
    p.add_argument("--from", dest="src", required=True,
                   help="模板工程名、Project\\x.xml，或外部客户包里的工程目录")
    p.add_argument("--keep-junk", action="store_true", help="连 __pycache__/备份文件一起复制")
    p.add_argument("--drop-backups", action="store_true",
                   help="把 backup_* 也当垃圾跳过（默认保留，避免误伤业务文件）")
    p.add_argument("--set-start", action="store_true",
                   help="同时把 MVP_QApp.cfg 的启动工程指向新工程")
    p.add_argument("--apply", action="store_true", help="执行复制（否则仅预览）")
    p.set_defaults(handler=lambda a: qappops.clone(
        a.name, a.src, a.apply, a.keep_junk, a.set_start, a.drop_backups))

    p = s.add_parser("diff", help="两个工程的差异（组件/界面控件与绑定/main.py 常量）")
    p.add_argument("a", help="基线工程（模板），可为外部包里的工程目录")
    p.add_argument("b", help="目标工程")
    p.add_argument("--only", choices=("project", "ui", "script"),
                   help="只看某一层（默认三层都看）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: qappops.diff_projects(a.a, a.b, a.only, a.json))

    p = s.add_parser("bootstrap", help="一条命令：复刻模板 →（可选）重建界面 → 自检")
    p.add_argument("name", help="新工程名")
    p.add_argument("--from", dest="src", required=True, help="模板工程（名或外部包里的工程目录）")
    p.add_argument("--keep-junk", action="store_true")
    p.add_argument("--sync", action="store_true", help="复刻后调 UITemplate 重建界面（需平台全退）")
    p.add_argument("--layout", choices=("standard", "preserve"), default="preserve")
    p.add_argument("--set-start", action="store_true")
    p.add_argument("--apply", action="store_true", help="真正执行；不加只预览复刻计划")
    p.set_defaults(handler=lambda a: qappops.bootstrap(
        a.name, a.src, a.apply, a.sync, a.layout, a.set_start, a.keep_junk))

    p = s.add_parser("log", help="QApp 日志：操作日志 csv / 平台日志 tail")
    lt = p.add_subparsers(dest="logcmd", required=True)
    q = lt.add_parser("csv", help="操作日志 log/<YYYYMMDD>.csv（GBK，时间/模块/用户/内容）")
    q.add_argument("--date", help="2026-11-26 或 20261126，默认今天")
    q.add_argument("--module", help="按模块名过滤（子串，如 CUserManagementUi）")
    q.add_argument("--user", help="按用户过滤")
    q.add_argument("--grep", help="正则，匹配内容/模块/用户")
    q.add_argument("--tail", type=int, default=0, help="只看最后 N 行")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: qappops.log_csv(
        a.date, a.module, a.user, a.grep, a.tail, a.json))
    q = lt.add_parser("tail", help="平台日志 log/<YYYYMMDD>.log 的末尾")
    q.add_argument("--date", help="2026-11-26 或 20261126，默认今天")
    q.add_argument("--lines", type=int, default=80)
    q.add_argument("--grep")
    q.set_defaults(handler=lambda a: qappops.log_tail(a.date, a.lines, a.grep))

    p = s.add_parser("monitor", help="外挂监控：只读采样 + 偏离记录（不改任何 QApp 文件）")
    mt = p.add_subparsers(dest="moncmd", required=True)
    q = mt.add_parser("init", help="生成 monitor/profile.json（阈值由 agent 直接改）")
    q.add_argument("--force", action="store_true")
    q.set_defaults(handler=lambda a: monitorops.init_profile(a.force))
    q = mt.add_parser("check", help="采样一次并判定（不写记录）")
    q.add_argument("--profile")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: monitorops.check(a.profile, a.json))
    q = mt.add_parser("run", help="持续监控，异常写入 monitor/<日期>.jsonl")
    q.add_argument("--profile")
    q.add_argument("--interval", type=int, default=0, help="秒；0 用 profile 的 interval_s")
    q.add_argument("--ticks", type=int, default=0, help="采样 N 次后退出（0=一直跑）")
    q.set_defaults(handler=lambda a: monitorops.run(a.profile, a.interval, a.ticks))
    q = mt.add_parser("peek", help="原样看最近 N 条生产记录（判定标准由 agent 决定）")
    q.add_argument("--rows", type=int, default=20)
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: monitorops.peek(a.rows, a.json))
    q = mt.add_parser("report", help="汇总某天记录的问题类别/次数/证据")
    q.add_argument("--date")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: monitorops.report(a.date, a.json))

    p = s.add_parser("link", help="MVP 工程 ↔ QApp 界面/脚本的离线交叉校验")
    p.add_argument("name", help="工程名，或外部包里的工程目录")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: qappops.link_project(a.name, a.json))

    p = s.add_parser("ui", help="界面文件 .ui 与 UITemplate 同步")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出 ui/*.ui 的控件与绑定数")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: qappops.ui_list(a.name))
    q = t.add_parser("widgets", help="某个 .ui 的控件与 whatsThis")
    q.add_argument("name")
    q.add_argument("file")
    q.set_defaults(handler=lambda a: qappops.ui_widgets(a.name, a.file))
    q = t.add_parser("show", help="控件树；给出控件名则列出它的全部属性")
    q.add_argument("name")
    q.add_argument("file")
    q.add_argument("widget", nargs="?")
    q.set_defaults(handler=lambda a: qappops.ui_show(a.name, a.file, a.widget))
    q = t.add_parser("edit", help="改控件属性（单个，或用 --batch 批量），默认预览")
    q.add_argument("name")
    q.add_argument("file")
    q.add_argument("widget", nargs="?")
    q.add_argument("--batch", help="批量：JSON 数组或 .json 文件，元素 {widget, text?, whatsThis?, …}")
    q.add_argument("--json", action="store_true", help="批量模式输出结构化结果")
    q.add_argument("--text")
    q.add_argument("--whats-this")
    q.add_argument("--tooltip")
    q.add_argument("--geometry", help="X,Y,W,H")
    q.add_argument("--visible", choices=("true", "false"))
    q.add_argument("--enabled", choices=("true", "false"))
    q.add_argument("--style-sheet")
    q.add_argument("--prop", action="append", default=[], metavar="NAME=VALUE[:KIND]",
                   help="任意属性，KIND ∈ string/bool/number/enum/rect，默认 string")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=_qapp_ui_edit)
    q = t.add_parser("copy", help="复制页面为新的 .ui（可改 class/windowTitle）")
    q.add_argument("name")
    q.add_argument("file")
    q.add_argument("dst")
    q.add_argument("--class", dest="cls")
    q.add_argument("--title")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: qappops.ui_copy(
        a.name, a.file, a.dst, a.cls, a.title, a.apply))
    q = t.add_parser("add", help="新增控件（插入容器/布局），默认预览")
    q.add_argument("name")
    q.add_argument("file")
    q.add_argument("cls", help="控件类名，如 QLabel / QLCDNumber / QPushButton")
    q.add_argument("--widget-name", dest="wname", help="objectName（默认按类名自增）")
    q.add_argument("--parent", help="父容器 objectName（默认根控件）")
    q.add_argument("--layout", help="目标布局 objectName（容器只有一个布局时可省略）")
    q.add_argument("--text")
    q.add_argument("--whats-this", dest="whats")
    q.add_argument("--geometry", help="X,Y,W,H（绝对布局省略则自动放在最下方）")
    q.add_argument("--row", type=int, help="网格布局的行（默认最后一行+1）")
    q.add_argument("--col", type=int, help="网格布局的列（默认 0）")
    q.add_argument("--prop", action="append",
                   help="额外属性 K=V[:string|bool|number|enum|rect]，可重复")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: qappops.ui_add_widget(
        a.name, a.file, a.cls, a.wname, a.parent, a.layout, a.text, a.whats,
        a.geometry, a.row, a.col, a.prop, a.apply))
    q = t.add_parser("del", help="删除一个控件（连同外层 <item>），默认预览")
    q.add_argument("name")
    q.add_argument("file")
    q.add_argument("widget")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: qappops.ui_del_widget(
        a.name, a.file, a.widget, a.apply))
    q = t.add_parser("check", help="离线完整性：工具页是否齐、objectName 是否重复、main.py 引用")
    q.add_argument("name")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: qappops.ui_check(a.name, a.json))
    q = t.add_parser("sync", help="UITemplate 生成/刷新界面（须先退出 MVP/QApp/Designer）")
    q.add_argument("name")
    q.add_argument("--layout", choices=("standard", "preserve"), default="preserve",
                   help="preserve=不动排版只补绑定（默认，适合已交付工程的复刻）；"
                        "standard=会重排控件位置（适合新建工程）")
    q.add_argument("--apply", action="store_true", help="备份并写入（否则仅预览）")
    q.add_argument("--json", action="store_true", help="取脚本自带的 report，输出结构化结果")
    q.set_defaults(handler=lambda a: qappops.ui_sync(a.name, a.layout, a.apply, a.json))
    q = t.add_parser("plan", help="UITemplate 结构化预览（不写盘，输出 JSON）")
    q.add_argument("name")
    q.add_argument("--layout", choices=("standard", "preserve"), default="standard")
    q.set_defaults(handler=lambda a: qappops.ui_plan(a.name, a.layout))

    p = s.add_parser("script", help="QApp 的 main.py")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="列出工程的 Python 脚本")
    q.add_argument("name")
    q.set_defaults(handler=lambda a: qappops.script_list(a.name))
    q = t.add_parser("check", help="语法编译 + objectName 绑定核对（不执行）")
    q.add_argument("name")
    q.add_argument("--syntax-only", action="store_true")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: qappops.script_check(a.name, a.syntax_only, a.json))
    q = t.add_parser("set-var", help="改 main.py 里的模块级字符串常量（如 cameraComName）")
    q.add_argument("name")
    q.add_argument("var")
    q.add_argument("value")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: qappops.script_set_var(
        a.name, a.var, a.value, a.apply))
    q = t.add_parser("append", help="向 main.py 末尾追加代码（写前编译检查）")
    q.add_argument("name")
    g2 = q.add_mutually_exclusive_group(required=True)
    g2.add_argument("--code", help="直接给代码")
    g2.add_argument("--file", help="从 UTF-8 文件读代码")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=_qapp_script_append)

    s.add_parser("pylib", help="pyLib 里界面脚本可用的模块").set_defaults(
        handler=lambda a: qappops.pylib_list())

    if os.environ.get("MVPCLI_SIM") == "1":
        _add_sim(s)

    p = s.add_parser("api", help="查询模拟器注册的 PythonQt/MVP 类")
    p.add_argument("class_name", nargs="?")
    p.add_argument("--dir", action="store_true", help="只列目录")
    p.set_defaults(handler=lambda a: qappops.query_api(a.class_name, a.dir))
    s.add_parser("doc", help="打印模拟器协议命令表（sim 已隐藏，仅作参考）").set_defaults(
        handler=lambda a: qappops.show_api_doc())


def _add_acp(s) -> None:
    p = s.add_parser("list", help="列出 ACP 工程（离线解析 .prj，不启动 ACP）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: acpops.list_projects(a.json))

    p = s.add_parser("info", help="工程概览：组件库 / 工厂 / 实例")
    p.add_argument("name")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: acpops.project_info(a.name, a.json))

    p = s.add_parser("attr", help="离线读属性：acp attr <工程> <组件.属性>")
    p.add_argument("name")
    p.add_argument("key")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: acpops.attr_get(a.name, a.key, a.json))

    p = s.add_parser("dataset", help="数据集目录统计（图片数 / 标注文件）")
    p.add_argument("name")
    p.add_argument("component")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: acpops.dataset_info(a.name, a.component, a.json))

    p = s.add_parser("split", help="修改训练集占比（改 .prj，默认预览）")
    p.add_argument("name")
    p.add_argument("component")
    p.add_argument("--ratio", type=int, required=True, help="训练集百分比 1-95")
    p.add_argument("--lock", action="store_true", help="同时锁定样本划分")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(handler=lambda a: acpops.dataset_split(
        a.name, a.component, a.ratio, a.lock, a.apply))

    p = s.add_parser("attr-all", help="离线列出组件的全部属性（来自 .prj）")
    p.add_argument("name")
    p.add_argument("component")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: acpops.attr_all(a.name, a.component, a.json))

    p = s.add_parser("train", help="训练任务（长任务，状态落盘）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("start", help="后台启动训练（桥脚本轮询并落盘）")
    q.add_argument("algo", help="算法组件名，如 YoloRotDet-5")
    q.add_argument("--project", default="", help="训练前加载的工程名")
    q.add_argument("--set", dest="pairs", default="",
                   help='训练前覆盖参数，如 "训练总轮数=1;训练集占比=0.8"')
    q.add_argument("--restore", action="store_true", help="结束后还原被覆盖的参数")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: acpops.train_start(
        a.algo, a.project, a.json, a.pairs, a.restore))
    q = t.add_parser("status", help="查看训练状态（默认最近一个任务）")
    q.add_argument("job_id", nargs="?", default="")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: acpops.train_status(a.job_id, a.json))
    q = t.add_parser("stop", help="请求中止训练")
    q.add_argument("job_id", nargs="?", default="")
    q.set_defaults(handler=lambda a: acpops.train_stop(a.job_id))

    p = s.add_parser("eval", help="数据集推理（长任务）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("run", help="触发全量数据集推理")
    q.add_argument("algo", help="算法组件名")
    q.add_argument("--project", default="")
    q.add_argument("--set", dest="pairs", default="",
                   help='推理前覆盖参数，如 "置信度阈值=0"')
    q.add_argument("--restore", action="store_true", help="结束后还原被覆盖的参数")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: acpops.eval_start(
        a.algo, a.project, a.json, a.pairs, a.restore))
    q = t.add_parser("result", help="离线读取最近一次推理结果")
    q.add_argument("name", help="ACP 工程名")
    q.add_argument("component", help="算法组件名")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: acpops.eval_result(a.name, a.component, a.json))

    p = s.add_parser("model", help="模型导出（长任务）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("export", help="触发导出推理模型")
    q.add_argument("algo")
    q.add_argument("--project", default="")
    q.add_argument("--out", default="", help="期望产物目录（记录用，不做搬运）")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: acpops.export_start(
        a.algo, a.project, a.out, a.json))

    p = s.add_parser("link", help="核对 MVP 推理工具引用的 ACP 组件与模型是否齐全")
    p.add_argument("mvp_project")
    p.add_argument("--project", default="new", help="ACP 工程名，默认 new")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=lambda a: acpops.link_mvp(
        a.project, a.mvp_project, a.json))

    p = s.add_parser("job", help="全部任务记录")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("list", help="任务列表")
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: acpops.job_list(a.json))
    q = t.add_parser("wait", help="阻塞直到任务结束（替代 sleep 轮询）")
    q.add_argument("job_id", nargs="?", default="")
    q.add_argument("--timeout", type=float, default=600.0)
    q.add_argument("--json", action="store_true")
    q.set_defaults(handler=lambda a: acpops.job_wait(a.job_id, a.timeout, 2.0, a.json))

    p = s.add_parser("bridge", help="桥脚本安装/卸载（改 ACP_Console.yaml，先备份）")
    t = p.add_subparsers(dest="sub", required=True)
    q = t.add_parser("status", help="当前 python_script 指向")
    q.set_defaults(handler=lambda a: acpops.bridge_status())
    q = t.add_parser("install", help="指向 acp_bridge.py（默认预览）")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: acpops.bridge_install(a.apply))
    q = t.add_parser("uninstall", help="从备份还原 yaml")
    q.set_defaults(handler=lambda a: acpops.bridge_uninstall())


def _qapp_ui_edit(args) -> int:
    """把命令行参数翻译成 [(属性名, 值, 类型)]，交给 qappops.ui_edit 统一处理。"""
    if args.batch:
        if args.widget or args.text is not None or args.whats_this is not None:
            raise SystemExit("--batch 不能和控件名/单控件属性混用")
        return qappops.ui_edit(args.name, args.file, None, [], args.apply,
                               batch=args.batch, as_json=args.json)
    if not args.widget:
        raise SystemExit("缺少控件名（或用 --batch 批量）")
    kinds = ("string", "bool", "number", "enum", "rect")
    changes = []
    if args.text is not None:
        changes.append(("text", args.text, "string"))
    if args.whats_this is not None:
        changes.append(("whatsThis", args.whats_this, "string"))
    if args.tooltip is not None:
        changes.append(("toolTip", args.tooltip, "string"))
    if args.geometry:
        changes.append(("geometry", args.geometry, "rect"))
    if args.visible is not None:
        changes.append(("visible", args.visible, "bool"))
    if args.enabled is not None:
        changes.append(("enabled", args.enabled, "bool"))
    if args.style_sheet is not None:
        changes.append(("styleSheet", args.style_sheet, "string"))
    for item in args.prop:
        name, eq, rest = item.partition("=")
        if not eq or not name.strip():
            raise SystemExit("--prop 需要 NAME=VALUE 形式，收到: %s" % item)
        value, kind = rest, "string"
        head, sep, tail = rest.rpartition(":")
        if sep and tail in kinds:
            value, kind = head, tail
        changes.append((name.strip(), value, kind))
    if not changes:
        raise SystemExit("没有要改的属性：用 --text / --whats-this / --geometry / --prop …")
    return qappops.ui_edit(args.name, args.file, args.widget, changes, args.apply)


def _qapp_script_append(args) -> int:
    if args.code is not None:
        code = args.code
    else:
        p = Path(args.file)
        if not p.exists():
            raise SystemExit("找不到代码文件: %s" % p)
        code = p.read_text(encoding="utf-8")
    return qappops.script_append(args.name, code, args.apply)


def _add_sim(s) -> None:
    # 默认不注册：QAppSimulator 内部是 MockMVP（getAttr 恒空、findWidget 恒找不到），
    # 对真实工程的验证价值很低。需要时设 MVPCLI_SIM=1 再启用。
    p = s.add_parser("sim", help="QAppSimulator stdin/stdout JSON 协议（实验，需 MVPCLI_SIM=1）")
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

    q = t.add_parser("session", help="常驻模拟器（多次 exec 只启动一个进程）")
    st = q.add_subparsers(dest="sesscmd", required=True)
    r = st.add_parser("start", help="启动常驻会话")
    r.add_argument("--id", default="default")
    r.add_argument("--idle", type=int, default=1800, help="空闲多少秒后自动退出")
    r.set_defaults(handler=lambda a: qappops.sim_session_start(a.id, a.idle))
    r = st.add_parser("exec", help="向会话下发一条命令（JSON，或 --file 给数组）")
    r.add_argument("--id", default="default", help=argparse.SUPPRESS)
    r.add_argument("payload", nargs="?", help='如 {"cmd":"getWidget","name":"f_labelInfo"}')
    r.add_argument("--file", help="JSON 文件（数组则顺序执行）")
    r.set_defaults(handler=lambda a: qappops.sim_session_exec(a.id, a.file or a.payload))
    r = st.add_parser("status", help="会话状态")
    r.add_argument("--id", default="default", help=argparse.SUPPRESS)
    r.add_argument("--json", action="store_true")
    r.set_defaults(handler=lambda a: qappops.sim_session_status(a.id, a.json))
    r = st.add_parser("stop", help="结束会话")
    r.add_argument("--id", default="default", help=argparse.SUPPRESS)
    r.set_defaults(handler=lambda a: qappops.sim_session_stop(a.id))

    p.set_defaults(handler=_sim_handler)


def _sim_handler(args) -> int:
    return qappops.run_op(args.simop, args)


# ---------------------------------------------------------------- 顶层公共
def _add_project(sub) -> None:
    g = sub.add_parser("project", help="MVP 工程文件：盘点/校验/备份/新建/保存/改名/删除")
    s = g.add_subparsers(dest="cmd2", required=True)

    p = s.add_parser("list", help="列出 Project/*.xml 及 VerifyFileLen 校验")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=_project_list)

    s.add_parser("holders", help="检查是否有程序持有工程（写工程前必须为“无”）").set_defaults(
        handler=lambda a: projectops.holders())

    p = s.add_parser("validate", help="重算 VerifyFileLen 并做结构自检（只读）")
    p.add_argument("name", nargs="?", help="工程名（默认全部）")
    p.add_argument("--json", action="store_true")
    p.add_argument("--strict", action="store_true", help="追加注册、工具归属及路由/画布一致性检查")
    p.set_defaults(handler=_project_validate)

    p = s.add_parser("info", help="单个工程概览（JSON）")
    p.add_argument("name")
    p.set_defaults(handler=lambda a: _out(projectops.summary(paths.project_file(a.name))))

    p = s.add_parser("new", help="新建工程：--from 复制模板 / --blank 从零建最小骨架")
    p.add_argument("name", help="新工程名")
    p.add_argument("--from", dest="src", help="模板工程名，如 test；与 --blank 二选一")
    p.add_argument("--blank", action="store_true",
                   help="从零创建最小骨架（组件管理器 + WebApi服务）")
    p.add_argument("--no-webapi", action="store_true",
                   help="--blank 时不附带 WebApi服务（默认附带，否则 attr/snap 不可用）")
    p.add_argument("--apply", action="store_true", help="执行（否则仅预览）")
    p.set_defaults(handler=_project_new)

    p = s.add_parser("backup", help="指纹备份工程文件")
    p.add_argument("names", nargs="+")
    p.add_argument("--dest")
    p.set_defaults(handler=_project_backup)

    p = s.add_parser("save", help="修复性保存：重算 VerifyFileLen")
    p.add_argument("name")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(handler=lambda a: projectops.save_project(a.name, a.apply))

    p = s.add_parser("rename", help="工程改名（含附属目录）")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(handler=lambda a: projectops.rename_project(a.old, a.new, a.apply))

    p = s.add_parser("del", help="删除工程（含附属目录，需 --force）")
    p.add_argument("name")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(handler=lambda a: projectops.delete_project(a.name, a.apply, a.force))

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
    rows = []
    for n in names:
        path = paths.project_file(n)
        ok, msgs = projectops.validate_file(path, strict=args.strict)
        rows.append({"project": path.name, "ok": ok, "messages": msgs})
        if not args.json:
            print("%s  %s" % ("OK  " if ok else "FAIL", path.name))
            for m in msgs:
                print("      " + m)
        bad += 0 if ok else 1
    if args.json:
        _out({"checked": len(rows), "failed": bad, "results": rows})
    elif len(names) > 1:
        print("-" * 50)
        print("%d 个工程，%d 个异常" % (len(names), bad))
    return 0 if not bad else 4


def _project_new(args) -> int:
    import shutil

    if args.blank:
        return projectops.create_blank(args.name, args.apply,
                                       webapi=not getattr(args, "no_webapi", False))
    if not args.src:
        raise SystemExit("请指定模板（--from <工程>）或 --blank 从零创建")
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
               "  mvpcli qapp bootstrap 新工程 --from 模板 --apply   复刻+自检\n"
               "  mvpcli qapp monitor check          外挂监控采样一次\n"
               "  mvpcli mvp run open test           点窗口（先 ui bridge-start）\n")
    p.add_argument("--version", action="version", version="VisionCLI " + __version__)
    sub = p.add_subparsers(dest="group", required=True)

    for key in paths.APPS:
        if key == "sim":        # QAppSimulator 是 MockMVP，暂时不对外暴露
            continue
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

    g = sub.add_parser("acp", help="ACP 训练平台（离线工程解析；在线能力走桥脚本）")
    s = g.add_subparsers(dest="cmd2", required=True)
    _add_acp(s)

    st = sub.add_parser("status", help="全部程序状态 + 工程持有进程")
    st.add_argument("--json", action="store_true")
    st.set_defaults(handler=_status_all)

    p.add_argument("--elevate", action="store_true",
                   help="以管理员身份重跑（UAC）；仅窗口类操作需要")
    p.add_argument("--via-task", action="store_true",
                   help="通过最高权限计划任务执行（零 UAC，需先 system task-install）")

    _add_project(sub)
    _add_log(sub)
    _add_ui(sub)
    _add_window_alias(sub)
    dp = sub.add_parser("doctor", help="环境自检：启动器/DLL/cfg/日志/崩溃框/WebApi")
    dp.add_argument("--json", action="store_true")
    dp.add_argument("--fix", action="store_true",
                    help="修复可自动处理的项（建日志目录、补缺失启动器）")
    dp.set_defaults(handler=lambda a: doctor.run(as_json=a.json, fix=a.fix))
    sub.add_parser("about", help="显示路径与版本").set_defaults(handler=_about)

    sp = sub.add_parser("shell", help="常驻命令循环：省掉每条命令 1~1.5s 的进程启动开销")
    sp.add_argument("--file", help="从文件逐行读命令（默认交互输入）")
    sp.set_defaults(handler=_shell)

    sysp = sub.add_parser("system", help="提权网关：最高权限计划任务（零 UAC）")
    t = sysp.add_subparsers(dest="sub", required=True)
    q = t.add_parser("task-install", help="创建最高权限任务（需管理员，一次性）")
    q.add_argument("--apply", action="store_true")
    q.add_argument("--limited", action="store_true", help="仅自测：用普通权限创建")
    q.set_defaults(handler=lambda a: taskgate.install(a.apply, a.limited))
    q = t.add_parser("task-status", help="查看任务状态")
    q.set_defaults(handler=lambda a: taskgate.status())
    q = t.add_parser("task-remove", help="删除任务")
    q.add_argument("--apply", action="store_true")
    q.set_defaults(handler=lambda a: taskgate.remove(a.apply))
    q = t.add_parser("task-run", help="通过任务执行: system task-run -- mvp run start")
    q.add_argument("argv", nargs=argparse.REMAINDER)
    q.set_defaults(handler=lambda a: taskgate.run([x for x in a.argv if x != "--"]))
    q = t.add_parser("whoami", help="显示当前权限（配合 --via-task 验证提权）")
    q.set_defaults(handler=lambda a: _whoami())
    return p


def _whoami() -> int:
    import getpass
    print("admin: %s" % ("是" if elevate.is_admin() else "否"))
    print("user : %s" % getpass.getuser())
    return 0


def _split(line: str) -> list[str]:
    """按 Windows 习惯切参数：引号内保留空格，反斜杠不当转义（路径原样）。"""
    import shlex
    try:
        toks = shlex.split(line, posix=False)
    except ValueError:
        toks = line.split()
    return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t
            for t in toks]


def _shell(args) -> int:
    """常驻循环：每条命令仍在同一进程内执行，不再重复启动 Python。

    退出：exit / quit / :q / Ctrl-Z。命令不用带 mvpcli 前缀。
    """
    path = getattr(args, "file", None)
    interactive = not path and sys.stdin.isatty()
    if interactive:
        print("mvpcli shell —— 直接输入命令（不要 mvpcli 前缀）；exit 退出；help 看用法")
    if path:
        text = Path(path).read_text(encoding="utf-8-sig")
        lines = text.splitlines()
    else:
        lines = None
    pending = iter(lines) if lines is not None else None
    aggregate_rc = 0
    while True:
        if pending is not None:
            line = next(pending, None)
            if line is None:
                break
        else:
            if interactive:
                try:
                    line = input("mvpcli> ")
                except EOFError:
                    print()
                    break
            else:
                line = sys.stdin.readline()
                if not line:
                    break
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower() in ("exit", "quit", ":q", "q"):
            break
        tokens = _split(line)
        if not tokens:
            continue
        if tokens[0] in ("help", "?"):
            build_parser().print_help()
            continue
        if tokens[0] == "shell":
            print("已经在 shell 里")
            continue
        try:
            rc = main(tokens)
        except SystemExit as e:          # argparse 的参数错误
            rc = int(e.code) if isinstance(e.code, int) else 1
        except Exception as e:           # 单条命令出错不能打死整个会话
            print("命令失败: %s: %s" % (type(e).__name__, e), file=sys.stderr)
            rc = 4
        if interactive:
            print("  [exit %s]" % rc)
        if path and rc:
            # 文件模式继续执行后续命令，但最终不能吞掉失败；较大的退出码代表更严重的失败。
            aggregate_rc = max(aggregate_rc, rc)
    return aggregate_rc if path else 0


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
    raw = list(sys.argv[1:] if argv is None else argv)
    worker_context = os.environ.get(taskgate.WORKER_ENV) == "1"
    if worker_context and (getattr(args, "via_task", False) or getattr(args, "elevate", False)):
        print("提权 worker 不允许再次提交提权任务", file=sys.stderr)
        return 2
    if not worker_context and getattr(args, "via_task", False):
        return taskgate.run([x for x in raw if x != "--via-task"])
    # 窗口类命令在普通权限下自动走已安装的最高权限任务，避免 UAC。
    # worker 子进程必须跳过这里，否则 --limited 会递归重新提交任务。
    if not worker_context and not getattr(args, "elevate", False) and not elevate.is_admin():
        grp, sub = getattr(args, "group", None), getattr(args, "cmd2", None)
        # 先判定命令是否适用网关，再查询计划任务（schtasks /query 较重，C35）
        auto = ((grp == "ui" and sub in ("window", "ops"))
                or (grp == "mvp" and sub in ("run", "start", "stop"))
                or (grp == "acp" and sub == "train" and getattr(args, "sub", "") == "start")
                or (grp == "acp" and sub == "eval" and getattr(args, "sub", "") == "run"))
        if auto and taskgate.exists():
            return taskgate.run(raw)
    if getattr(args, "elevate", False) and not elevate.is_admin():
        return elevate.relaunch([x for x in raw if x != "--elevate"])
    handler = getattr(args, "handler", None)
    if handler is None:
        build_parser().print_help()
        return 2
    try:
        return int(handler(args) or 0)
    except errors.RuntimeFailure as e:
        if "--json" in raw:
            print(json.dumps({"ok": False, "error": str(e), "returncode": 5},
                             ensure_ascii=False, indent=2))
        else:
            print(str(e), file=sys.stderr)
        return 5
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
