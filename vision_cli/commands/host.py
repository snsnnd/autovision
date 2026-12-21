"""Parser registration for host commands (split from cli.build_parser)."""

from __future__ import annotations

import argparse

from . import CommandContext


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    host_dom = ctx.domain("host")

    # host
    host_p = sub.add_parser("host", parents=[common], help="MVPlatform/MVP_Console 宿主控制、日志与身份核验")
    host_sub = host_p.add_subparsers(dest="action", required=True)
    p = host_sub.add_parser("status", parents=[common], help="查询当前 exe 对应的宿主进程状态")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--check", action="store_true", help="未运行返回 1")
    p.set_defaults(op="host.status", handler=lambda a: host_dom.host_status(ctx.cfg(a), target=a.target, check=a.check))

    p = host_sub.add_parser("state", parents=[common], help="汇总宿主进程、WebApi、当前工程、工作状态与待固化计划")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--url")
    p.set_defaults(op="host.state", handler=lambda a: host_dom.host_state(ctx.cfg(a), target=a.target, url=a.url))

    p = host_sub.add_parser("verify", parents=[common], help="核验宿主进程、工程身份、WebApi 与组件树")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--project")
    p.add_argument("--allow-empty", action="store_true")
    p.add_argument("--url")
    p.set_defaults(op="host.verify", handler=lambda a: host_dom.host_verify(
        ctx.cfg(a), target=a.target, project=a.project, allow_empty=a.allow_empty, url=a.url
    ))

    p = host_sub.add_parser("native-state", parents=[common],
                            help="通过 native 18066 读取当前工程/工作状态/组件列表")
    p.add_argument("--url")
    p.set_defaults(op="host.native_state", handler=lambda a: host_dom.native_host_state(
        ctx.cfg(a), url=a.url
    ))

    p = host_sub.add_parser("native-open", parents=[common],
                            help="通过 当前工程名称 打开/切换工程并读回校验")
    p.add_argument("project")
    p.add_argument("--url")
    p.add_argument("--timeout", type=float, default=10.0)
    p.set_defaults(op="host.native_open", handler=lambda a: host_dom.native_open_project(
        ctx.cfg(a), a.project, url=a.url, timeout=a.timeout
    ))

    p = host_sub.add_parser("native-save", parents=[common],
                            help="通过 保存当前工程 保存并校验文件（默认当前工程名）")
    p.add_argument("target", nargs="?")
    p.add_argument("--url")
    p.add_argument("--timeout", type=float, default=60.0)
    p.set_defaults(op="host.native_save", handler=lambda a: host_dom.native_save_project(
        ctx.cfg(a), a.target, url=a.url, timeout=a.timeout
    ))

    p = host_sub.add_parser("native-start", parents=[common], help="通过 启停开关 启动工程并校验工作状态")
    p.add_argument("--url")
    p.add_argument("--timeout", type=float, default=10.0)
    p.set_defaults(op="host.native_start", handler=lambda a: host_dom.native_run_project(
        ctx.cfg(a), start=True, url=a.url, timeout=a.timeout
    ))

    p = host_sub.add_parser("native-stop", parents=[common], help="通过 启停开关 停止工程并校验工作状态")
    p.add_argument("--url")
    p.add_argument("--timeout", type=float, default=10.0)
    p.set_defaults(op="host.native_stop", handler=lambda a: host_dom.native_run_project(
        ctx.cfg(a), start=False, url=a.url, timeout=a.timeout
    ))

    p = host_sub.add_parser("native-path", parents=[common],
                            help="通过 COMMANAGER_GETPATHINFO(209) 读取 app/工程/子牌号目录")
    p.add_argument("--url")
    p.set_defaults(op="host.native_path", handler=lambda a: host_dom.native_path_info(
        ctx.cfg(a), url=a.url
    ))

    p = host_sub.add_parser("login", parents=[common], help="确认运行中 MVPlatform 的启动登录对话框")
    p.add_argument("--target", choices=["mvp"], default="mvp")
    p.add_argument("--timeout", type=float, default=15.0)
    p.set_defaults(op="host.login", handler=lambda a: host_dom.host_login(
        ctx.cfg(a), target=a.target, timeout=a.timeout
    ))

    p = host_sub.add_parser("open", parents=[common], help="向运行中的 MVPlatform 发送打开工程指令并校验加载")
    p.add_argument("project")
    p.add_argument("--target", choices=["mvp"], default="mvp")
    p.add_argument("--no-submit", action="store_true", help="只弹出文件对话框并检查控件，不提交打开")
    p.add_argument("--restart", action="store_true", help="正常退出空闲 GUI 宿主再冷启动目标工程，使用 Native 复验")
    p.add_argument("--backend", choices=["native", "powershell", "auto"], default="native",
                   help="窗口驱动后端：native（进程内 Win32，默认）/ powershell（交互会话计划任务）/ auto（native 失败后回退）")
    p.add_argument("--timeout", type=float, default=40.0)
    p.set_defaults(op="host.open", handler=lambda a: host_dom.host_open(
        ctx.cfg(a), a.project, target=a.target, submit=not a.no_submit,
        timeout=a.timeout, backend=a.backend, restart=a.restart
    ))

    p = host_sub.add_parser("windows", parents=[common], help="枚举宿主或指定 PID 的顶层窗口（只读诊断）")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--pid", type=int)
    p.set_defaults(op="host.windows", handler=lambda a: host_dom.host_windows(
        ctx.cfg(a), target=a.target, pid=a.pid
    ))

    p = host_sub.add_parser("modules", parents=[common], help="列出宿主进程已加载模块（诊断 Com_dll 工厂加载失败）")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--pid", type=int)
    p.add_argument("--match", help="按模块名或路径子串过滤（不区分大小写）")
    p.set_defaults(op="host.modules", handler=lambda a: host_dom.host_modules(
        ctx.cfg(a), target=a.target, pid=a.pid, match=a.match
    ))

    p = host_sub.add_parser("screenshot", parents=[common], help="抓取交互桌面 PNG；跨会话时通过计划任务在目标会话执行")
    p.add_argument("--out", required=True, help="输出 PNG 路径")
    p.add_argument("--session", default="interactive",
                   help="目标会话：interactive（默认，活动控制台）或显式会话号")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--timeout", type=float, default=30.0)
    p.set_defaults(op="host.screenshot", handler=lambda a: host_dom.host_screenshot(
        ctx.cfg(a), out=a.out, session=a.session, target=a.target, timeout=a.timeout
    ))

    p = host_sub.add_parser(
        "exec-session", parents=[common],
        help="在交互会话中通过临时计划任务执行命令（默认预览，加 --apply 生效）",
    )
    p.add_argument("--session", default="interactive",
                   help="目标会话：interactive（默认）或显式会话号")
    p.add_argument("--no-elevated", dest="elevated", action="store_false", default=True,
                   help="以 LIMITED 运行级别创建任务（默认 HIGHEST）")
    p.add_argument("--timeout", type=float, default=120.0)
    p.add_argument("--apply", action="store_true", help="显式创建并运行临时计划任务")
    p.add_argument("argv", nargs=argparse.REMAINDER,
                   help="要执行的命令与参数（建议写在 -- 之后）")
    p.set_defaults(op="host.exec_session", handler=lambda a: host_dom.host_exec_session(
        ctx.cfg(a), a.argv, apply=a.apply, session=a.session,
        elevated=a.elevated, timeout=a.timeout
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
    p.add_argument("--skip-preflight", action="store_true",
                   help="跳过启动前的工程严格校验与资源检查")
    p.add_argument("--para-strict", dest="para_strict", action="store_true",
                   help="将相机参数描述文件预检 warning 视为 ValidationError（默认仅 warning）")
    p.set_defaults(op="host.start", handler=lambda a: host_dom.host_start(
        ctx.cfg(a), target=a.target, project=a.project, run=a.run, ensure_webapi=a.ensure_webapi,
        webapi_port=a.webapi_port, window_mode=a.window, dry_run=a.dry_run,
        skip_preflight=a.skip_preflight, para_strict=a.para_strict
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
        ctx.cfg(a), target=a.target, save=a.save, force=a.force, timeout=a.timeout,
        no_persist=a.no_persist, project=a.project, url=a.url
    ))

    p = host_sub.add_parser("logs", parents=[common], help="读取并解码 GBK 平台运行日志")
    p.add_argument("--tail", type=int, default=50)
    p.add_argument("--errors", action="store_true")
    p.add_argument("--day", help="YYYYMMDD，默认今天")
    p.add_argument("--compact", action="store_true", help="按内容去重重复告警并保留最近时间戳与计数")
    p.add_argument("--exclude-noise", dest="exclude_noise", action="store_true", help="强制过滤 TCC 调试打印与正常断连噪声行（--errors 默认已开启）")
    p.add_argument("--include-noise", dest="include_noise", action="store_true", help="在 --errors 下保留 TCC 调试打印与正常断连噪声行")
    p.add_argument("--since-last-start", dest="since_last_session", action="store_true", help="仅读取最近一次宿主启动会话后的日志")
    p.set_defaults(op="host.logs", handler=lambda a: host_dom.host_logs(
        ctx.cfg(a), tail=a.tail, errors_only=a.errors, day=a.day,
        compact=a.compact, exclude_noise=(True if a.exclude_noise else None),
        include_noise=a.include_noise, since_last_session=a.since_last_session
    ))

    p = host_sub.add_parser("eval", parents=[common], help="单命令闭环评测：启动运行 -> 多帧采样汇总 -> 抓图 -> 停止")
    p.add_argument("project")
    p.add_argument("--attr", action="append", dest="attrs", help="采样属性 组件.属性（可重复）")
    p.add_argument("--frames", type=int, default=10, help="目标采样的不同计数值帧数（默认 10）")
    p.add_argument("--sync-comp", help="计数同步组件（如 检测结果综合-4）")
    p.add_argument("--sync-attr", help="自定义计数同步属性")
    p.add_argument("--snap", action="append", dest="snaps", help="抓图 组件:输出路径（可重复）")
    p.add_argument("--tail", type=int, default=20, help="附带提取最近错误日志行数")
    p.add_argument("--interval", type=float, default=0.25, help="轮询间隔秒数（默认 0.25）")
    p.add_argument("--timeout", type=float, default=45.0, help="采样阶段超时秒数（默认 45）")
    p.add_argument("--window", choices=["minimized", "hidden", "normal"], default="minimized")
    p.add_argument("--save", action="store_true", help="退出时保存修改（默认不保存）")
    p.add_argument("--save-report", dest="save_report", help="将全量逐帧原始指标保存为 JSON 文件")
    p.add_argument("--compact", action="store_true", help="精简返回（仅输出汇总统计与异常日志，省略逐帧明细）")
    p.add_argument("--wait", type=float, default=0.0, help="每次 --snap 的帧同步等待秒数（>0 时触发 capture_window_stable 锁帧，默认 0）")
    p.add_argument("--shm", help="可选：Win32 SPSC 原子共享内存环名（传 auto 或当工程含 atomic-shm 脚本时自动替换轮询采样）")
    p.add_argument("--ensure-webapi", action="store_true")
    p.set_defaults(op="host.eval", handler=lambda a: host_dom.host_eval(
        ctx.cfg(a), a.project, attrs=a.attrs, frames=a.frames, sync_comp=a.sync_comp,
        sync_attr=a.sync_attr, snaps=a.snaps, tail=a.tail, interval=a.interval, timeout=a.timeout,
        window_mode=a.window, save=a.save, save_report=a.save_report, compact=a.compact,
        wait=a.wait, shm=a.shm, ensure_webapi=a.ensure_webapi
    ))

    cfg_p = host_sub.add_parser("cfg", parents=[common], help="MVPlatform.cfg / MVP_Console.cfg 读写")
    cfg_sub = cfg_p.add_subparsers(dest="cfg_action", required=True)
    p = cfg_sub.add_parser("get", parents=[common], help="读取 cfg")
    p.add_argument("key", nargs="?")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.set_defaults(op="host.cfg.get", handler=lambda a: host_dom.cfg_get(ctx.cfg(a), a.key, target=a.target))

    p = cfg_sub.add_parser("set", parents=[common], help="写入 cfg")
    p.add_argument("pairs", nargs="+")
    p.add_argument("--target", choices=["mvp", "console"], default="mvp")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="host.cfg.set", handler=lambda a: host_dom.cfg_set(ctx.cfg(a), a.pairs, apply=a.apply, target=a.target))
