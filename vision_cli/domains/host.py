"""Host process, cfg, log inspection, and identity verification commands."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import RuntimeFailure, UsageError
from .. import host_client as hc


def host_status(cfg: RuntimeConfig, *, target: str = "mvp", check: bool = False) -> CommandResult:
    from .. import win_ui

    exe_path, _ = win_ui.target_paths(cfg, target)
    procs = win_ui.running_processes(exe_path)
    ports = hc.listening_ports_for_exe(exe_path) if procs else []
    pids = [p.pid for p in procs]
    data = {
        "target": target,
        "running": bool(procs),
        "pids": pids,
        "exe": str(exe_path),
        "exe_exists": exe_path.is_file(),
        "listening_ports": ports,
    }
    text = f"{exe_path.name}: {'运行中 pid=' + ','.join(map(str, pids)) if procs else '未运行'} (ports={ports})"
    rc = 1 if (check and not procs) else 0
    return CommandResult(data=data, text=text, returncode=rc, phase="check" if rc else "ok")


def host_verify(
    cfg: RuntimeConfig,
    *,
    target: str = "mvp",
    project: str | None = None,
    allow_empty: bool = False,
    url: str | None = None,
) -> CommandResult:
    from .. import win_ui

    exe_path, _ = win_ui.target_paths(cfg, target)
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, required: bool = True) -> None:
        checks.append({"name": name, "ok": bool(ok), "required": required, "detail": detail})

    procs = win_ui.running_processes(exe_path)
    add("process", bool(procs), f"pid={','.join(str(p.pid) for p in procs)}" if procs else f"{exe_path.name} 未运行")

    expected_stem = None
    if project:
        proj_path = cfg.resolve_project_file(project)
        expected_stem = proj_path.stem.casefold()
        add("target_project", proj_path.is_file(), str(proj_path))
    else:
        add("target_project", True, "未指定目标工程", required=False)

    host_proj = None
    host_state = None
    components: list[str] = []
    base = None
    if procs:
        try:
            base = hc.discover_base(exe_path, url=url, timeout=1.0)
            attrs = hc.get_attributes(base, ["组件管理器.当前工程名称", "组件管理器.工作状态"])
            host_proj = attrs.get("组件管理器.当前工程名称")
            host_state = attrs.get("组件管理器.工作状态")
            actual_stem = Path(str(host_proj or "")).stem.casefold()
            id_ok = bool(host_proj) and (expected_stem is None or actual_stem == expected_stem)
            add("project_identity", id_ok, f"project={host_proj!r}, state={host_state!r}")
            add("webapi", True, base)
            components = hc.get_components(base)
            add("component_tree", bool(components), f"count={len(components)}", required=not allow_empty)
        except RuntimeFailure as exc:
            add("webapi", False, str(exc))
            add("component_tree", False, "未能读取组件树", required=not allow_empty)
    else:
        add("webapi", False, "宿主未运行")
        add("component_tree", False, "宿主未运行", required=not allow_empty)

    ok = all(row["ok"] for row in checks if row["required"])
    lines = [f"宿主验收: {'通过' if ok else '失败'}"]
    lines.extend(f"  {'OK  ' if row['ok'] else 'FAIL'} {row['name']}: {row['detail']}" for row in checks)
    return CommandResult(
        data={
            "ok": ok,
            "target": target,
            "base": base,
            "project": host_proj,
            "state": host_state,
            "components": components,
            "checks": checks,
        },
        text="\n".join(lines),
        returncode=0 if ok else 1,
        phase="ok" if ok else "check",
        error=None if ok else "宿主验收未通过",
    )


def _collect_host_state(cfg: RuntimeConfig, *, target: str = "mvp", url: str | None = None) -> dict[str, Any]:
    from .. import win_ui
    from . import runtime as rt_dom

    exe_path, _ = win_ui.target_paths(cfg, target)
    procs = win_ui.running_processes(exe_path)
    ports = hc.listening_ports_for_exe(exe_path) if procs else []
    pids = [p.pid for p in procs]
    base = None
    webapi_online = False
    project_name = None
    work_state = None
    components_count = 0
    if procs and (ports or url):
        try:
            base = hc.discover_base(exe_path, url=url, timeout=0.8)
            attrs = hc.get_attributes(base, ["组件管理器.当前工程名称", "组件管理器.工作状态"])
            project_name = attrs.get("组件管理器.当前工程名称")
            work_state = attrs.get("组件管理器.工作状态")
            components_count = len(hc.get_components(base))
            webapi_online = True
        except RuntimeFailure:
            pass
    pending_persist: dict[str, int] = {}
    pdir = cfg.state_dir / "persist_plans"
    if pdir.is_dir():
        import json as _json
        for pf in sorted(pdir.glob("*.json")):
            try:
                pdata = _json.loads(pf.read_text(encoding="utf-8"))
                cnt = len(pdata.get("pairs") or {}) if isinstance(pdata, dict) else 0
                if cnt:
                    pending_persist[pf.stem] = cnt
            except Exception:
                pass
    return {
        "target": target,
        "running": bool(procs),
        "pids": pids,
        "exe": str(exe_path),
        "exe_exists": exe_path.is_file(),
        "listening_ports": ports,
        "webapi_online": webapi_online,
        "base": base,
        "project": project_name,
        "work_state": work_state,
        "components_count": components_count,
        "pending_persist": pending_persist,
    }


def host_state(cfg: RuntimeConfig, *, target: str = "mvp", url: str | None = None) -> CommandResult:
    """Aggregate host process, port, WebApi, active project, work state, and pending persist summary."""
    data = _collect_host_state(cfg, target=target, url=url)
    text = (
        f"{target}: running={data['running']} project={data['project']} "
        f"state={data['work_state']} webapi={data['webapi_online']}"
    )
    return CommandResult(data=data, text=text)


def host_start(
    cfg: RuntimeConfig,
    *,
    target: str = "mvp",
    project: str | None = None,
    run: bool = False,
    ensure_webapi: bool = False,
    webapi_port: int | None = None,
    window_mode: str = "minimized",
    dry_run: bool = False,
) -> CommandResult:
    from .. import win_ui

    data = win_ui.start_host(
        cfg,
        target=target,
        project=project,
        run=run,
        ensure_webapi=ensure_webapi,
        webapi_port=webapi_port,
        window_mode=window_mode,
        dry_run=dry_run,
    )
    if not dry_run:
        data["host_state"] = _collect_host_state(cfg, target=target)
    return CommandResult(data=data, text=f"{target} start: {data}")


def host_stop(
    cfg: RuntimeConfig,
    *,
    target: str = "mvp",
    save: bool | None = None,
    force: bool = False,
    timeout: float = 8.0,
    no_persist: bool = False,
    project: str | None = None,
    url: str | None = None,
) -> CommandResult:
    from .. import win_ui
    from . import runtime as rt_dom

    active_proj = project
    if not active_proj and not no_persist and target == "mvp":
        pre_state = _collect_host_state(cfg, target=target, url=url)
        if pre_state.get("project"):
            active_proj = str(pre_state["project"])

    data = win_ui.stop_host(cfg, target=target, save=save, force=force, timeout=timeout)
    if data.get("stopped") and not no_persist and save is not True and active_proj:
        persisted = rt_dom.apply_pending_persist(cfg, active_proj)
        if persisted:
            data["persisted_plan"] = persisted
    data["host_state"] = _collect_host_state(cfg, target=target, url=url)
    return CommandResult(data=data, text=f"{target} stop: {data}")


def host_logs(
    cfg: RuntimeConfig,
    *,
    tail: int = 50,
    errors_only: bool = False,
    day: str | None = None,
) -> CommandResult:
    from .. import win_ui

    data = win_ui.read_logs(cfg, tail=tail, errors_only=errors_only, day=day)
    lines = data["lines"] if data["exists"] else [f"日志文件不存在: {data['path']}"]
    return CommandResult(data=data, text="\n".join(lines))


def cfg_get(cfg: RuntimeConfig, key: str | None = None, *, target: str = "mvp") -> CommandResult:
    from .. import win_ui

    _, cfg_path = win_ui.target_paths(cfg, target)
    vals = win_ui.cfg_values(cfg_path)
    if key is not None:
        if key not in vals:
            raise UsageError(f"配置项不存在: {key}")
        return CommandResult(data={"key": key, "value": vals[key]}, text=f"{key}={vals[key]}")
    lines = [f"{k} = {v}" for k, v in vals.items()]
    return CommandResult(data={"path": str(cfg_path), "values": vals}, text="\n".join(lines))


def cfg_set(cfg: RuntimeConfig, pairs: list[str], *, apply: bool = False, target: str = "mvp") -> CommandResult:
    from .. import win_ui

    parsed: list[tuple[str, str]] = []
    for item in pairs:
        if "=" not in item:
            raise UsageError(f"格式应为 KEY=VALUE，收到: {item}")
        k, v = item.split("=", 1)
        if not k.strip():
            raise UsageError(f"配置键不能为空: {item}")
        parsed.append((k.strip(), v))
    data = win_ui.cfg_set(cfg, parsed, apply=apply, target=target)
    return CommandResult(data=data, text=f"cfg set: {data}")
