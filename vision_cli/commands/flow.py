"""Parser registration for flow commands (split from cli.build_parser)."""

from __future__ import annotations

import argparse
import sys

from . import CommandContext


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    daemon_dom = ctx.domain("daemon")
    flow_dom = ctx.domain("flow")

    # daemon (Persistent loopback HTTP JSON-RPC process hosting background collectors)
    daemon_p = sub.add_parser("daemon", parents=[common], help="管理 vision_cli 常驻后台进程（IPC / 持久采集容器）")
    daemon_sub = daemon_p.add_subparsers(dest="action", required=True)

    p = daemon_sub.add_parser("status", parents=[common], help="查看常驻 daemon 运行状态与后台采集任务")
    p.set_defaults(op="daemon.status", handler=lambda a: daemon_dom.daemon_status(ctx.cfg(a)))

    p = daemon_sub.add_parser("start", parents=[common], help="在后台拉起 vision_cli 常驻 daemon（幂等）")
    p.add_argument("--port", type=int, default=0, help="指定回环监听端口（默认 0 自动分配）")
    p.add_argument("--timeout", type=float, default=8.0)
    p.set_defaults(op="daemon.start", handler=lambda a: daemon_dom.daemon_start(
        ctx.cfg(a), port=a.port, timeout=a.timeout
    ))

    p = daemon_sub.add_parser("stop", parents=[common], help="优雅停止全部后台采集任务并关闭 daemon")
    p.add_argument("--timeout", type=float, default=5.0)
    p.set_defaults(op="daemon.stop", handler=lambda a: daemon_dom.daemon_stop(ctx.cfg(a), timeout=a.timeout))

    p = daemon_sub.add_parser("run", parents=[common], help="在前台运行常驻 daemon（适合桌面终端/计划任务托管）")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0)
    p.set_defaults(op="daemon.run", handler=lambda a: daemon_dom.daemon_run(
        ctx.cfg(a), host=a.host, port=a.port
    ))

    p = daemon_sub.add_parser("exec", parents=[common], help="通过已运行的常驻 daemon 进程内执行子命令")
    p.add_argument("--timeout", type=float, default=60.0)
    p.add_argument("cmd", nargs=argparse.REMAINDER, help="要转发执行的 CLI 参数（如 project list）")
    def _exec(a: argparse.Namespace):
        cfg = ctx.cfg(a)
        cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
        # Only forward explicit client overrides. Absent paths belong to the
        # server, and flags on the inner command still have final precedence.
        paths = []
        for key in ("bin_dir", "project_dir", "state_dir"):
            if getattr(a, key, None):
                paths.extend(["--" + key.replace("_", "-"), str(getattr(cfg, key))])
        return daemon_dom.daemon_exec(cfg, paths + cmd if cmd else [], timeout=a.timeout)

    p.set_defaults(op="daemon.exec", handler=_exec)

    p = daemon_sub.add_parser("install-autostart", parents=[common], help="注册 Windows 开机最高权限自启计划任务（默认预览，加 --apply 生效）")
    p.add_argument("--task-name", dest="task_name", default="VisionCliDaemon")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--exe", dest="exe_path", help="显式指定 vcli.exe 路径")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="daemon.install_autostart", handler=lambda a: daemon_dom.daemon_install_autostart(
        ctx.cfg(a), task_name=a.task_name, port=a.port, exe_path=a.exe_path, apply=a.apply
    ))

    p = daemon_sub.add_parser("uninstall-autostart", parents=[common], help="卸载 Windows 开机自启计划任务（默认预览，加 --apply 生效）")
    p.add_argument("--task-name", dest="task_name", default="VisionCliDaemon")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="daemon.uninstall_autostart", handler=lambda a: daemon_dom.daemon_uninstall_autostart(
        ctx.cfg(a), task_name=a.task_name, apply=a.apply
    ))
    # collect (Connect-Only hybrid collector: bypass dir watch + low-rate WebApi snap)
    col_p = sub.add_parser("collect", parents=[common], help="管理仅连接(Connect-Only)的旁路+WebApi混合后台采集任务")
    col_sub = col_p.add_subparsers(dest="action", required=True)

    def _collect_sources(a: argparse.Namespace):
        raw = getattr(a, "sources_json", None)
        path = getattr(a, "sources_file", None)
        if path:
            from pathlib import Path as _Path

            return _Path(path).read_text(encoding="utf-8-sig")
        if raw == "-":
            return sys.stdin.read()
        return raw

    def _add_collect_args(cp: argparse.ArgumentParser, *, default_min_age: float, allow_job_flags: bool) -> None:
        cp.add_argument("--project", required=True, help="目标运行工程名（仅匹配时采样，不匹配跳过）")
        if allow_job_flags:
            cp.add_argument("--job-id", dest="job_id", help="任务名（默认取归一化工程名）")
        cp.add_argument("--url", help="可选：显式 WebApi 基础地址")
        cp.add_argument("--comp", dest="snap_comp", help="可选：WebApi 定期抓图组件（如 图像检测器-3）")
        cp.add_argument("--image", dest="image_attr", default="输出图像")
        cp.add_argument("--attrs", help="可选：随同采集的逗号分隔属性名")
        cp.add_argument("--wait", type=float, default=0.0, help="WebApi 采样锁帧窗口（0=非阻塞）")
        cp.add_argument("--sync-comp", dest="sync_comp")
        cp.add_argument("--status-attr", dest="status_attr", help="判定 OK/NG 的属性名")
        cp.add_argument("--ng-values", dest="ng_values")
        cp.add_argument("--ok-values", dest="ok_values")
        cp.add_argument("--watch-dir", dest="watch_dirs", action="append", default=[], help="旁路图像目录（可重复多次）")
        cp.add_argument("--shm", dest="shm_names", action="append", default=[],
                        help="Win32 SPSC 原子共享内存环名（可重复多次；由 atomic-shm 脚本写入，daemon 异步落盘）")
        cp.add_argument("--sources-json", dest="sources_json",
                        help="多相机源对象数组 JSON（camera_id/snap_comp/shm_name/image_attr/attrs/wait/sync_comp/status_attr）；传 - 从 stdin 读取")
        cp.add_argument("--sources-file", dest="sources_file", help="从文件读取多相机源 JSON")
        cp.add_argument("--min-file-age", dest="min_file_age", type=float, default=default_min_age)
        cp.add_argument("--allow-stopped", dest="allow_stopped", action="store_true", help="工程暂停时也允许 WebApi 读取")
        cp.add_argument("--max-items", dest="max_items", type=int)
        cp.add_argument("--max-bytes", dest="max_bytes", type=int)
        if allow_job_flags:
            cp.add_argument("--sample-interval", dest="sample_interval", type=float, default=2.0)
            cp.add_argument("--poll-interval", dest="poll_interval", type=float, default=0.5)
            cp.add_argument("--no-auto-daemon", dest="no_auto_daemon", action="store_true", help="不自动拉起常驻 daemon")

    p = col_sub.add_parser("start", parents=[common], help="在常驻 daemon 中启动后台混合采集任务")
    _add_collect_args(p, default_min_age=0.15, allow_job_flags=True)
    p.set_defaults(op="collect.start", handler=lambda a: daemon_dom.collect_start(
        ctx.cfg(a),
        project=a.project,
        job_id=a.job_id,
        url=a.url,
        snap_comp=a.snap_comp,
        image_attr=a.image_attr,
        attrs=a.attrs,
        wait=a.wait,
        sync_comp=a.sync_comp,
        status_attr=a.status_attr,
        ng_values=a.ng_values,
        ok_values=a.ok_values,
        sample_interval=a.sample_interval,
        poll_interval=a.poll_interval,
        watch_dirs=a.watch_dirs,
        shm_names=a.shm_names,
        min_file_age=a.min_file_age,
        allow_stopped=a.allow_stopped,
        max_items=a.max_items,
        max_bytes=a.max_bytes,
        sources=_collect_sources(a),
        auto_daemon=not a.no_auto_daemon,
    ))

    p = col_sub.add_parser("stop", parents=[common], help="停止指定或全部后台采集任务")
    p.add_argument("--job-id", dest="job_id", help="任务名（省略则停止全部任务）")
    p.set_defaults(op="collect.stop", handler=lambda a: daemon_dom.collect_stop(ctx.cfg(a), job_id=a.job_id))

    p = col_sub.add_parser("status", parents=[common], help="查看常驻采集任务队列与缓冲统计")
    p.set_defaults(op="collect.status", handler=lambda a: daemon_dom.collect_status(ctx.cfg(a)))

    p = col_sub.add_parser("once", parents=[common], help="立即在本地执行一次非阻塞混合采集周期（不启常驻进程）")
    _add_collect_args(p, default_min_age=0.0, allow_job_flags=False)
    p.set_defaults(op="collect.once", handler=lambda a: daemon_dom.collect_once(
        ctx.cfg(a),
        project=a.project,
        url=a.url,
        snap_comp=a.snap_comp,
        image_attr=a.image_attr,
        attrs=a.attrs,
        wait=a.wait,
        sync_comp=a.sync_comp,
        status_attr=a.status_attr,
        ng_values=a.ng_values,
        ok_values=a.ok_values,
        watch_dirs=a.watch_dirs,
        shm_names=a.shm_names,
        min_file_age=a.min_file_age,
        allow_stopped=a.allow_stopped,
        max_items=a.max_items,
        max_bytes=a.max_bytes,
        sources=_collect_sources(a),
    ))
    # flow (arbitrary user-composable CLI workflow runner & macros)
    flow_p = sub.add_parser("flow", parents=[common], help="任意组合步骤编排器与可参数化宏库（进程内连续执行+变量引用+错误补偿）")
    flow_sub = flow_p.add_subparsers(dest="action", required=True)

    p = flow_sub.add_parser("run", parents=[common], help="按任意 JSON 步骤序列连续执行多个 vision_cli 命令")
    p.add_argument("--spec", dest="spec_file", help="flow JSON 文件路径（传 - 从 stdin 读取）")
    p.add_argument("--spec-json", dest="spec_json", help="直接传入 flow JSON 字符串（传 - 从 stdin 读取）")
    p.add_argument("--name", help="运行已保存的 flow 宏名称（来自 <state_dir>/flows/）")
    p.add_argument("--var", action="append", dest="vars", help="覆盖或注入变量 KEY=VALUE（可多次传入）")
    p.add_argument("--verbose", action="store_true", help="展开每步完整 data（默认仅失败步与 expose=true 步返回 data）")
    p.add_argument("--strict-plan", dest="strict_plan", action="store_true",
                   help="执行前严格校验计划；计划失败时不执行任何步骤")
    p.add_argument("--stop-after", dest="stop_after", metavar="STEP_ID",
                   help="执行到指定顶层步骤后暂停，剩余步骤标记 skipped（finally 仍执行）")
    p.add_argument("--max-steps", dest="max_steps", type=int,
                   help="最多执行指定数量的顶层步骤，其余标记 skipped")
    p.add_argument("--problems-only", "--errors-only", dest="problems_only", action="store_true",
                   help="只返回失败步骤与精简问题摘要，省略成功步骤 data（别名 --errors-only）")
    p.set_defaults(op="flow.run", handler=lambda a: flow_dom.flow_run(
        ctx.cfg(a),
        spec_file=a.spec_file,
        spec_json=a.spec_json,
        name=a.name,
        vars_list=a.vars,
        verbose=a.verbose,
        strict_plan=getattr(a, "strict_plan", False),
        stop_after=getattr(a, "stop_after", None),
        max_steps=getattr(a, "max_steps", None),
        problems_only=getattr(a, "problems_only", False),
    ))

    for _flow_action, _flow_handler, _flow_help in (
        ("validate", flow_dom.flow_validate, "只校验 flow 结构、引用、参数和副作用声明，不执行任何步骤"),
        ("plan", flow_dom.flow_plan, "生成展开后的执行计划和副作用摘要，不执行任何步骤"),
    ):
        p = flow_sub.add_parser(_flow_action, parents=[common], help=_flow_help)
        p.add_argument("--spec", dest="spec_file", help="flow JSON 文件路径（传 - 从 stdin 读取）")
        p.add_argument("--spec-json", dest="spec_json", help="直接传入 flow JSON 字符串（传 - 从 stdin 读取）")
        p.add_argument("--name", help="读取已保存的 flow 宏名称")
        p.add_argument("--var", action="append", dest="vars", help="覆盖或注入变量 KEY=VALUE（可多次传入）")
        p.set_defaults(op=f"flow.{_flow_action}", handler=(
            lambda a, fn=_flow_handler: ctx.flow_planning(a, fn)
        ))

    p = flow_sub.add_parser("save", parents=[common], help="校验并保存自定义 flow 宏到 <state_dir>/flows/")
    p.add_argument("name", help="保存的宏名称")
    p.add_argument("--spec", dest="spec_file", help="flow JSON 文件路径（传 - 从 stdin 读取）")
    p.add_argument("--spec-json", dest="spec_json", help="直接传入 flow JSON 字符串（传 - 从 stdin 读取）")
    p.add_argument("--overwrite", action="store_true", help="允许覆盖已有宏")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="flow.save", handler=lambda a: flow_dom.flow_save(
        ctx.cfg(a),
        a.name,
        spec_file=a.spec_file,
        spec_json=a.spec_json,
        overwrite=a.overwrite,
        apply=a.apply,
    ))

    p = flow_sub.add_parser("list", parents=[common], help="列出已保存的 flow 宏")
    p.set_defaults(op="flow.list", handler=lambda a: flow_dom.flow_list(ctx.cfg(a)))

    p = flow_sub.add_parser("show", parents=[common], help="查看指定 flow 宏定义")
    p.add_argument("name")
    p.set_defaults(op="flow.show", handler=lambda a: flow_dom.flow_show(ctx.cfg(a), a.name))

    p = flow_sub.add_parser("delete", parents=[common], help="删除指定 flow 宏")
    p.add_argument("name")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(op="flow.delete", handler=lambda a: flow_dom.flow_delete(ctx.cfg(a), a.name, apply=a.apply))

    p = flow_sub.add_parser("inspect", parents=[common], help="查看指定 flow run 的持久化记录与步骤结果")
    p.add_argument("run_id")
    p.add_argument("--problems-only", "--errors-only", dest="problems_only", action="store_true",
                   help="只返回失败步骤与精简问题摘要（别名 --errors-only）")
    p.set_defaults(op="flow.inspect", handler=lambda a: flow_dom.flow_inspect(
        ctx.cfg(a), a.run_id, problems_only=getattr(a, "problems_only", False)
    ))

    p = flow_sub.add_parser("resume", parents=[common], help="恢复 paused 的 flow run：从 next_step 继续且不重跑已完成步骤")
    p.add_argument("run_id")
    p.add_argument("--verbose", action="store_true", help="展开恢复执行时每步完整 data")
    p.set_defaults(op="flow.resume", handler=lambda a: flow_dom.flow_resume(
        ctx.cfg(a), a.run_id, verbose=a.verbose
    ))

    p = flow_sub.add_parser("cancel", parents=[common], help="将非终态 flow run 标记为 cancelled（不终止正在执行的进程）")
    p.add_argument("run_id")
    p.set_defaults(op="flow.cancel", handler=lambda a: flow_dom.flow_cancel(ctx.cfg(a), a.run_id))

    p = flow_sub.add_parser("runs", parents=[common], help="按更新时间倒序列出最近 flow run 摘要")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(op="flow.runs", handler=lambda a: flow_dom.flow_runs(ctx.cfg(a), limit=a.limit))
