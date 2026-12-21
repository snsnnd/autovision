"""Host process, cfg, log inspection, and identity verification commands."""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
from typing import Any

from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import ConflictError, RuntimeFailure, UsageError, ValidationError
from .. import host_client as hc
from .. import xml_store as xs


def host_status(cfg: RuntimeConfig, *, target: str = "mvp", check: bool = False) -> CommandResult:
    from .. import win_ui

    exe_path, _ = win_ui.target_paths(cfg, target)
    procs = win_ui.running_processes(exe_path)
    endpoints = hc.listening_endpoints_for_exe(exe_path) if procs else []
    if procs and not endpoints:
        # Preserve the legacy port probe as a compatibility fallback for
        # restricted/mock process contexts where endpoint ownership is hidden.
        endpoints = [{"pid": None, "process": None, "address": None, "port": port}
                     for port in hc.listening_ports_for_exe(exe_path)]
    ports = sorted({int(item["port"]) for item in endpoints})
    pids = [p.pid for p in procs]
    data = {
        "target": target,
        "running": bool(procs),
        "pids": pids,
        "exe": str(exe_path),
        "exe_exists": exe_path.is_file(),
        "listening_ports": ports,
        "endpoints": endpoints,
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
            base = hc.discover_base(exe_path, url=url, timeout=1.0, cfg=cfg)
            attrs = hc.get_attributes(base, ["组件管理器.当前工程名称", "组件管理器.工作状态"])
            host_proj = attrs.get("组件管理器.当前工程名称")
            host_state = attrs.get("组件管理器.工作状态")
            actual_stem = Path(str(host_proj or "")).stem.casefold()
            id_ok = bool(host_proj) and (expected_stem is None or actual_stem == expected_stem)
            add("project_identity", id_ok, f"project={host_proj!r}, state={host_state!r}")
            runtime_transport = "native_18066" if str(base).startswith("native://") else "http_webapi"
            add("runtime_transport", True, f"{runtime_transport} ({base})")
            components = hc.get_components(base)
            add("component_tree", bool(components), f"count={len(components)}", required=not allow_empty)
        except RuntimeFailure as exc:
            add("runtime_transport", False, str(exc))
            add("component_tree", False, "未能读取组件树", required=not allow_empty)
    else:
        add("runtime_transport", False, "宿主未运行")
        add("component_tree", False, "宿主未运行", required=not allow_empty)

    ok = all(row["ok"] for row in checks if row["required"])
    transport = "native_18066" if (base and str(base).startswith("native://")) else ("webapi" if base else None)
    lines = [f"宿主验收: {'通过' if ok else '失败'}"]
    lines.extend(f"  {'OK  ' if row['ok'] else 'FAIL'} {row['name']}: {row['detail']}" for row in checks)
    return CommandResult(
        data={
            "ok": ok,
            "target": target,
            "base": base,
            "transport": transport,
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
    endpoints = hc.listening_endpoints_for_exe(exe_path) if procs else []
    if procs and not endpoints:
        # Preserve the legacy port probe as a compatibility fallback for
        # restricted/mock process contexts where endpoint ownership is hidden.
        endpoints = [{"pid": None, "process": None, "address": None, "port": port}
                     for port in hc.listening_ports_for_exe(exe_path)]
    ports = sorted({int(item["port"]) for item in endpoints})
    pids = [p.pid for p in procs]
    base = None
    transport = None
    runtime_transport = None
    native_online = False
    native_error = None
    webapi_online = False
    project_name = None
    work_state = None
    components_count = 0
    from .. import native_client as nc
    native_possible = (
        os.environ.get("VCLI_NO_NATIVE") != "1"
        and nc.find_native_bridge(cfg) is not None
        and nc.native_tcp_alive("127.0.0.1", nc.NATIVE_TCP_PORT, timeout=0.25)
    )
    if procs and (ports or url or native_possible):
        try:
            base = hc.discover_base(exe_path, url=url, timeout=0.8, cfg=cfg)
            native_error = getattr(base, "evidence", {}).get("native_health", {}).get("error")
            attrs = hc.get_attributes(base, ["组件管理器.当前工程名称", "组件管理器.工作状态"])
            project_name = attrs.get("组件管理器.当前工程名称")
            work_state = attrs.get("组件管理器.工作状态")
            components_count = len(hc.get_components(base))
            is_native = str(base).startswith("native://")
            transport = "native_18066" if is_native else "webapi"
            runtime_transport = "native_18066" if is_native else "http_webapi"
            native_online = is_native
            webapi_online = not is_native
        except RuntimeFailure as exc:
            native_error = (exc.details.get("native_health") or {}).get("error") or native_error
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
        "endpoints": endpoints,
        "transport": transport,
        "runtime_transport": runtime_transport,
        "native_online": native_online,
        **({"native_probe_error": native_error} if native_error else {}),
        "webapi_online": webapi_online,
        "base": base,
        "project": project_name,
        "work_state": work_state,
        "components_count": components_count,
        "pending_persist": pending_persist,
    }


def host_state(cfg: RuntimeConfig, *, target: str = "mvp", url: str | None = None) -> CommandResult:
    """Aggregate host process, port, runtime transport, active project, work state, and pending persist summary."""
    data = _collect_host_state(cfg, target=target, url=url)
    text = (
        f"{target}: running={data['running']} project={data['project']} "
        f"state={data['work_state']} transport={data['transport'] or 'offline'}"
    )
    return CommandResult(data=data, text=text)

class HostLiveReader:
    """Persistent host reader for frequent UI polling.

    Repeatedly calling one-shot ``discover_base`` / ``get_attributes`` opens a
    fresh native process/TCP connection per poll, which makes the MVP native
    server log "Connected by client!" / "有客户端退出!当前客户数:0" every second.
    This reader keeps one persistent connection (NativeSession for 18066, HTTP
    keep-alive for WebApi) and derives transport from the process endpoint table
    without raw TCP probes.
    """

    def __init__(self, cfg: RuntimeConfig, *, target: str = "mvp") -> None:
        self.cfg = cfg
        self.target = target
        self.lock = __import__("threading").Lock()
        self._native_session = None
        self._native_key = None
        self._http_conn = None
        self._http_key = None
        self.last_components: list[str] = []

    def _close_native(self) -> None:
        session, self._native_session = self._native_session, None
        self._native_key = None
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    def _close_http(self) -> None:
        conn, self._http_conn = self._http_conn, None
        self._http_key = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        with self.lock:
            self._close_native()
            self._close_http()

    def _native(self, host: str):
        key = (str(self.cfg.bin_dir), host)
        if self._native_session is None or self._native_key != key:
            self._close_native()
            from ..native_session import NativeSession
            session = NativeSession(
                self.cfg,
                serve_supported=True,
                local=False,
                host=host,
                timeout=5.0,
            )
            session.open()
            self._native_session = session
            self._native_key = key
        return self._native_session

    def _http(self, port: int, path: str, payload: dict[str, Any], timeout: float = 3.0) -> dict[str, Any]:
        key = (int(port), str(self.cfg.bin_dir))
        if self._http_conn is None or self._http_key != key:
            self._close_http()
            self._http_conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
            self._http_key = key
        conn = self._http_conn
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json, */*", "Connection": "keep-alive"}
        for attempt in (0, 1):
            reused = conn.sock is not None
            try:
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
                request_path = path if path.startswith("/") else "/mvp/" + path
                conn.request("POST", request_path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                status = resp.status
                if str(resp.getheader("Connection") or "").lower() == "close":
                    self._close_http()
                if status >= 400:
                    detail = raw.decode("utf-8", errors="replace").strip()
                    raise RuntimeFailure(
                        f"HTTP {status} {path}: {detail[:400] or '(空响应体)'}",
                        details={"http_status": status, "body": detail[:400], "transport": "http"},
                    )
                if not raw:
                    raise RuntimeFailure(f"WebApi 返回空响应体: {path}")
                try:
                    parsed = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError as exc:
                    raise RuntimeFailure(f"WebApi 返回非 JSON 内容: {str(exc)[:200]}") from exc
                if not isinstance(parsed, dict):
                    raise RuntimeFailure("WebApi 响应必须是 JSON 对象")
                return parsed
            except (http.client.HTTPException, OSError) as exc:
                self._close_http()
                if reused and attempt == 0:
                    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
                    self._http_conn = conn
                    self._http_key = key
                    continue
                raise RuntimeFailure(f"无法连接 WebApi (127.0.0.1:{port}): {exc}") from exc
        raise RuntimeFailure("WebApi 请求失败")

    def _pending_persist(self) -> dict[str, int]:
        pending: dict[str, int] = {}
        pdir = self.cfg.state_dir / "persist_plans"
        if not pdir.is_dir():
            return pending
        for pf in sorted(pdir.glob("*.json")):
            try:
                pdata = json.loads(pf.read_text(encoding="utf-8"))
                cnt = len(pdata.get("pairs") or {}) if isinstance(pdata, dict) else 0
                if cnt:
                    pending[pf.stem] = cnt
            except Exception:
                pass
        return pending

    def snapshot(self) -> dict[str, Any]:
        from .. import win_ui
        from .. import host_client as hc
        from .. import native_client as nc

        exe_path, _ = win_ui.target_paths(self.cfg, target=self.target)
        procs = win_ui.running_processes(exe_path)
        endpoints = hc.listening_endpoints_for_exe(exe_path) if procs else []
        if procs and not endpoints:
            endpoints = [{"pid": None, "process": None, "address": None, "port": port}
                         for port in hc.listening_ports_for_exe(exe_path)]
        ports = sorted({int(item["port"]) for item in endpoints})
        pids = [p.pid for p in procs]
        data: dict[str, Any] = {
            "target": self.target,
            "running": bool(procs),
            "pids": pids,
            "exe": str(exe_path),
            "exe_exists": exe_path.is_file(),
            "listening_ports": ports,
            "endpoints": endpoints,
            "transport": None,
            "runtime_transport": None,
            "native_online": False,
            "webapi_online": False,
            "base": None,
            "project": None,
            "work_state": None,
            "components_count": 0,
            "pending_persist": self._pending_persist(),
        }
        if not procs:
            self._close_native()
            self._close_http()
            self.last_components = []
            return data

        native_possible = (
            os.environ.get("VCLI_NO_NATIVE") != "1"
            and nc.find_native_bridge(self.cfg) is not None
            and nc.native_bridge_compatibility(self.cfg).get("compatible") is not False
        )
        error: str | None = None
        attrs: dict[str, Any] = {}
        components: list[str] = []
        base = None
        def read_native():
            nonlocal components, error
            try:
                session = self._native("127.0.0.1")
                keys = ["组件管理器.当前工程名称", "组件管理器.工作状态"]
                res = session.request("get", keys=keys, timeout=3.0)["data"]
                raw_values = res.get("values") if isinstance(res, dict) else None
                attrs = {k: None if (not isinstance(raw_values, dict)) else raw_values.get(k) for k in keys}
                tree = session.request("tree", timeout=3.0)["data"]
                components = [str(x) for x in (tree.get("components") or []) if str(x).strip()]
                base = f"native://127.0.0.1:{nc.NATIVE_TCP_PORT}"
                data.update({
                    "transport": "native_18066", "runtime_transport": "native_18066",
                    "native_online": True, "webapi_online": False, "base": base,
                    "project": attrs.get("组件管理器.当前工程名称"),
                    "work_state": attrs.get("组件管理器.工作状态"),
                    "components_count": len(components),
                })
            except Exception as exc:
                self._close_native()
                error = f"{type(exc).__name__}: {exc}"[:300]
        http_ports = [p for p in ports if p != nc.NATIVE_TCP_PORT]
        preferred = self._http_key[0] if self._http_key else hc.DEFAULT_PORT
        for port in sorted(http_ports, key=lambda p: (p != preferred, p)):
            if port:
                try:
                    base = hc.base_of(port)
                    attrs_payload = dict(hc.ROUTES["get-attributes"], attrNames=[
                        "组件管理器.当前工程名称", "组件管理器.工作状态"
                    ])
                    attrs_resp = self._http(port, "get-attributes", attrs_payload, timeout=0.8)
                    names = attrs_resp.get("attrNames")
                    vals = attrs_resp.get("attrVals")
                    if isinstance(names, list) and isinstance(vals, list) and len(names) == len(vals):
                        attrs = dict(zip(names, vals))
                    elif isinstance(vals, list) and len(vals) == 2:
                        attrs = {"组件管理器.当前工程名称": vals[0], "组件管理器.工作状态": vals[1]}
                    else:
                        raise RuntimeFailure("get-attributes 响应缺少 attrVals")
                    if not attrs.get("组件管理器.当前工程名称") or attrs.get("组件管理器.工作状态") is None:
                        raise RuntimeFailure("宿主未返回工程或工作状态")
                    comp_resp = self._http(port, "get-components-list", hc.ROUTES["get-components-list"])
                    comps = comp_resp.get("compNames")
                    if not isinstance(comps, list):
                        raise RuntimeFailure("get-components-list 响应缺少 compNames 数组")
                    components = [str(x) for x in comps if str(x).strip()]
                    data.update({
                        "transport": "webapi", "runtime_transport": "http_webapi",
                        "native_online": False, "webapi_online": True, "base": base,
                        "project": attrs.get("组件管理器.当前工程名称"),
                        "work_state": attrs.get("组件管理器.工作状态"),
                        "components_count": len(components),
                    })
                    self._close_native()
                    error = None
                    break
                except Exception as exc:
                    self._close_http()
                    error = f"{type(exc).__name__}: {exc}"[:300]
        else:
            if native_possible and nc.NATIVE_TCP_PORT in ports:
                error = None
                read_native()
        self.last_components = components
        if error:
            data["native_probe_error"] = error
        return data

    def verify(self, project: str | None = None, *, allow_empty: bool = False) -> dict[str, Any]:
        snapshot = self.snapshot()
        checks: list[dict[str, Any]] = []

        def add(name: str, ok: bool, detail: str, required: bool = True) -> None:
            checks.append({"name": name, "ok": bool(ok), "required": required, "detail": detail})

        running = bool(snapshot.get("running"))
        add("process", running,
            f"pid={','.join(str(x) for x in snapshot.get('pids') or [])}" if running else "MVPlatform.exe 未运行")
        expected_stem = None
        if project:
            proj_path = self.cfg.resolve_project_file(project)
            expected_stem = proj_path.stem.casefold()
            add("target_project", proj_path.is_file(), str(proj_path))
        else:
            add("target_project", True, "未指定目标工程", required=False)
        transport = snapshot.get("transport")
        if running and transport:
            host_proj = snapshot.get("project")
            actual_stem = Path(str(host_proj or "")).stem.casefold()
            id_ok = bool(host_proj) and (expected_stem is None or actual_stem == expected_stem)
            add("project_identity", id_ok, f"project={host_proj!r}, state={snapshot.get('work_state')!r}")
            add("runtime_transport", True, f"{transport} ({snapshot.get('base')})")
            add("component_tree", bool(snapshot.get("components_count")),
                f"count={snapshot.get('components_count')}", required=not allow_empty)
        elif running:
            err = snapshot.get("native_probe_error") or "未能连接运行中的宿主传输"
            add("runtime_transport", False, str(err))
            add("component_tree", False, "未能读取组件树", required=not allow_empty)
        else:
            add("runtime_transport", False, "宿主未运行")
            add("component_tree", False, "宿主未运行", required=not allow_empty)
        ok = all(row["ok"] for row in checks if row["required"])
        components = list(self.last_components) if running else []
        data = {
            "ok": ok,
            "target": self.target,
            "base": snapshot.get("base"),
            "transport": transport,
            "project": snapshot.get("project") if running else None,
            "state": snapshot.get("work_state") if running else None,
            "components": components,
            "checks": checks,
        }
        lines = [f"宿主验收: {'通过' if ok else '失败'}"]
        lines.extend(f"  {'OK  ' if row['ok'] else 'FAIL'} {row['name']}: {row['detail']}" for row in checks)
        return {
            "ok": ok,
            "data": data,
            "error": None if ok else "宿主验收未通过",
            "text": "\n".join(lines),
        }


def _native_host(cfg: RuntimeConfig, url: str | None = None) -> tuple[str, str]:
    from .. import native_client as nc

    base = hc.discover_base(cfg.exe_path, url=url, timeout=1.2, cfg=cfg)
    if not nc.is_native_url(base):
        health = getattr(base, "evidence", {}).get("native_health") or {}
        raise RuntimeFailure(
            "该命令需要运行中的 native 18066 宿主" + hc.native_failure_hint(health),
            details={"native_health": health},
        )
    return base, nc.parse_native_host(base)


def native_host_state(cfg: RuntimeConfig, *, url: str | None = None) -> CommandResult:
    """Read project/work state/components through the native 18066 channel."""
    from .. import native_client as nc

    base, host = _native_host(cfg, url)
    values = nc.get_attr_values(
        cfg,
        ["组件管理器.当前工程名称", "组件管理器.工作状态", "组件管理器.工程界面的组件"],
        host=host,
    )["values"]
    status_raw = str(values.get("组件管理器.工作状态") or "")
    status_map = {"0": "offline", "1": "idle", "2": "working", "3": "stopping", "4": "starting"}
    components = [x for x in str(values.get("组件管理器.工程界面的组件") or "").split(";") if x]
    data = {
        "transport": "native_18066",
        "base": base,
        "project": values.get("组件管理器.当前工程名称"),
        "work_state_raw": status_raw,
        "work_state": status_map.get(status_raw.strip(), status_raw or "unknown"),
        "components": components,
        "components_count": len(components),
    }
    return CommandResult(
        data=data,
        text=f"native host: project={data['project']} state={data['work_state']} components={len(components)}",
    )


def native_open_project(
    cfg: RuntimeConfig,
    project: str,
    *,
    url: str | None = None,
    timeout: float = 10.0,
) -> CommandResult:
    """Require both project identity and a populated tree after the switch."""
    from .. import native_client as nc
    import time as _time

    base, host = _native_host(cfg, url)
    target = str(project).strip()
    if not target:
        raise UsageError("project 不能为空")
    if not target.casefold().endswith(".xml"):
        target += ".xml"
    expected = {target.casefold(), Path(target).name.casefold(), Path(target).stem.casefold()}
    health = getattr(base, "evidence", {}).get("native_health") or {}
    version = health.get("runtime_version")
    if version in ("2.5.2701.0", "2.5.2726.0"):
        # This SDK can lose its TCP service during a remote project change.
        key = "组件管理器.当前工程名称"
        current = nc.get_attr_values(cfg, [key], host=host)["values"].get(key)
        if str(current or "").strip().casefold() not in expected:
            raise ConflictError(
                f"{version} 原生热切换可能导致宿主失联，未发送写入。空闲 GUI 可使用 host open <工程> --restart；"
                "请处置当前工程后使用 host stop 和 host start --project 冷启动目标工程",
                details={"requested": target, "current": current, "runtime_version": version,
                         "write_attempted": False},
            )
    else:
        nc.set_attributes(cfg, {"组件管理器.当前工程名称": target}, host=host)
    deadline = _time.monotonic() + max(0.5, timeout)
    last = None
    while _time.monotonic() < deadline:
        last = nc.get_attr_values(cfg, ["组件管理器.当前工程名称"], host=host)["values"].get(
            "组件管理器.当前工程名称"
        )
        if str(last or "").strip().casefold() in expected:
            components = nc.get_components(cfg, host=host)
            if components:
                return CommandResult(
                    data={"opened": True, "project": last, "transport": "native_18066", "base": base,
                          "components_count": len(components)},
                    text=f"已通过 native 打开工程: {last}",
                )
        _time.sleep(0.15)
    matched = str(last or "").strip().casefold() in expected
    raise RuntimeFailure(
        f"打开工程后组件树为空: {target}" if matched else
        f"打开工程后读回不一致: requested={target!r}, readback={last!r}",
        details={"transport": "native", "base": base, "requested": target, "readback": last,
                 "components_count": 0 if matched else None}, partial=True,
    )


def native_save_project(
    cfg: RuntimeConfig,
    target: str | None = None,
    *,
    url: str | None = None,
    timeout: float = 60.0,
) -> CommandResult:
    """Save via 保存当前工程, then strictly validate the exported XML without rewriting it."""
    from .. import native_client as nc

    base, host = _native_host(cfg, url)
    save_target = (target or "").strip()
    if not save_target:
        save_target = str(
            nc.get_attr_values(cfg, ["组件管理器.当前工程名称"], host=host)["values"].get(
                "组件管理器.当前工程名称"
            )
            or ""
        ).strip()
    if not save_target:
        raise UsageError("未指定保存目标且无法读取当前工程名称")
    if not Path(save_target).suffix:
        save_target += ".xml"
    data = nc.save_project(cfg, save_target, host=host, timeout=timeout)
    path = Path(data["path"])
    if not path.is_absolute():
        # Connect-mode cwd is bin_dir; the kernel reports Windows separators.
        path = cfg.bin_dir / str(path).replace("\\", os.sep)
    text = xs.read_text(path)
    report = xs.validate_text(text, strict=True)
    if not report.ok:
        details = {**data, "path": str(path.resolve()), "verified": False,
                   "errors": list(report.errors), "write_state": "mismatch",
                   "scope_states": {"disk": "mismatch"}}
        if "VerifyFileLen" not in text and text.startswith('<Component name="组件管理器"'):
            details["repair_plan"] = {"repair_verify_len": True}
        raise ValidationError(
            f"原生另存文件已存在但严格校验失败：{report.errors[0]}。请停机后核对文件，勿重复保存",
            details=details, partial=True,
        )
    return CommandResult(
        data={**data, "path": str(path.resolve()), "transport": "native_18066", "base": base},
        text=f"已通过 native 保存工程: {path.resolve()}",
    )


def native_run_project(
    cfg: RuntimeConfig,
    *,
    start: bool,
    url: str | None = None,
    timeout: float = 10.0,
) -> CommandResult:
    """Start/stop the project and verify 工作状态 reaches working/idle."""
    from .. import native_client as nc
    import time as _time

    base, host = _native_host(cfg, url)
    nc.set_attributes(cfg, {"组件管理器.启停开关": "true" if start else "false"}, host=host)
    want = "2" if start else "1"
    deadline = _time.monotonic() + max(0.5, timeout)
    last = ""
    while _time.monotonic() < deadline:
        last = str(
            nc.get_attr_values(cfg, ["组件管理器.工作状态"], host=host)["values"].get(
                "组件管理器.工作状态"
            )
            or ""
        ).strip()
        if last == want:
            break
        _time.sleep(0.15)
    if last != want:
        raise RuntimeFailure(
            f"启停后工作状态未达预期: want={want}, readback={last}",
            details={"transport": "native", "base": base, "want": want, "readback": last},
        )
    return CommandResult(
        data={"started": bool(start), "work_state": last, "transport": "native_18066", "base": base},
        text=f"native 工程{'启动' if start else '停止'}完成 (工作状态={last})",
    )


def native_path_info(cfg: RuntimeConfig, *, url: str | None = None) -> CommandResult:
    """COMMANAGER_GETPATHINFO(209): app dir / project dir / sub-project dir."""
    from .. import native_client as nc

    base, host = _native_host(cfg, url)
    result = nc.component_command(cfg, "组件管理器", 209, host=host)
    parts = result["output"].split(b"\x00")
    decoded = [nc._gbk_decode(p) for p in parts[:3]]
    while len(decoded) < 3:
        decoded.append("")
    data = {
        "app_dir": decoded[0],
        "project_dir": decoded[1],
        "sub_project_dir": decoded[2],
        "transport": "native_18066",
        "base": base,
    }
    return CommandResult(
        data=data,
        text=f"app_dir={data['app_dir']}\nproject_dir={data['project_dir']}\nsub_project_dir={data['sub_project_dir']}",
    )


def host_windows(
    cfg: RuntimeConfig,
    *,
    target: str = "mvp",
    pid: int | None = None,
) -> CommandResult:
    """Enumerate top-level windows for the target host (or an explicit pid)."""
    from .. import win_ui

    pids = [int(pid)] if pid is not None else [
        p.pid for p in win_ui.running_processes(win_ui.target_paths(cfg, target)[0])
    ]
    rows = win_ui.list_windows(pids) if pids else []
    data = {
        "target": target,
        "pid": int(pid) if pid is not None else None,
        "pids": pids,
        "windows": rows,
        "count": len(rows),
        "running": bool(pids),
    }
    if rows:
        text = "\n".join(
            f"hwnd={row['hwnd']} pid={row['pid']} visible={row['visible']} "
            f"enabled={row['enabled']} class={row['class_name']!r} title={row['title']!r}"
            for row in rows
        )
    else:
        text = "未发现顶层窗口" + ("" if pids else "（宿主未运行且未指定 --pid）")
    return CommandResult(data=data, text=text)


def host_modules(
    cfg: RuntimeConfig,
    *,
    target: str = "mvp",
    pid: int | None = None,
    match: str | None = None,
) -> CommandResult:
    """List loaded modules of the host process to diagnose Com_dll load failures."""
    from .. import win_ui

    if pid is not None:
        target_pid = int(pid)
        pids = [target_pid]
    else:
        pids = [p.pid for p in win_ui.running_processes(win_ui.target_paths(cfg, target)[0])]
        if not pids:
            raise RuntimeFailure(f"{target} 宿主未运行且未指定 --pid，无法枚举模块")
        target_pid = pids[0]
    data = win_ui.list_process_modules(target_pid, match=match)
    data.update({"target": target, "match": match})
    lines = [f"pid={target_pid} modules={data['count']} source={data['source']}"]
    for row in data["modules"]:
        lines.append(f"  {row['name']}: {row['path']}")
    return CommandResult(data=data, text="\n".join(lines))


def host_screenshot(
    cfg: RuntimeConfig,
    *,
    out: str,
    session: Any = "interactive",
    target: str = "mvp",
    timeout: float = 30.0,
) -> CommandResult:
    """Capture the interactive desktop to ``out`` (read-only evidence)."""
    from .. import win_ui

    data = win_ui.capture_desktop(out, session=session, timeout=timeout)
    data["target"] = target
    return CommandResult(
        data=data,
        text=f"已抓取桌面 -> {data['out']} ({data['size']} bytes, session={data['session']}, mode={data['mode']})",
    )


def host_exec_session(
    cfg: RuntimeConfig,
    argv: list[str],
    *,
    apply: bool = False,
    session: Any = "interactive",
    elevated: bool = True,
    timeout: float = 120.0,
) -> CommandResult:
    """Run an arbitrary command in the interactive session via a temporary task.

    Without ``--apply`` this only returns the task/command plan (no schtasks
    call, no UAC).  ``--apply`` is the explicit privileged execution switch.
    """
    from .. import session_runner

    args = [str(token) for token in (argv or [])]
    # argparse.REMAINDER keeps the ``--`` separator on this parser version.
    while args and args[0] == "--":
        args = args[1:]
    if not args:
        raise UsageError("exec-session 需要提供要执行的命令（例如 -- cmd /c echo hi）")
    if not apply:
        plan = session_runner.plan_session_run(args, session=session, elevated=elevated)
        plan["applied"] = False
        plan["effect_tier"] = plan.get("effect_tier") or "previewed"
        plan["apply_hint"] = "加 --apply 才会创建/运行计划任务"
        return CommandResult(
            data=plan,
            text=(
                f"预览会话执行: {plan['command_line']} "
                f"(session={plan.get('session')}, task={plan.get('task_name')}, "
                f"run_level={plan.get('run_level')})"
            ),
        )
    result = session_runner.run_in_session(
        args, session=session, elevated=elevated, timeout=timeout
    )
    result["effect_tier"] = "applied_to_system"
    rc = 0 if result.get("returncode") == 0 else 1
    return CommandResult(
        data=result,
        text=(
            f"会话命令完成: exit={result.get('returncode')} "
            f"task={result.get('task_name')} session={result.get('session')}"
        ),
        returncode=rc,
        phase="ok" if rc == 0 else "runtime",
        error=None if rc == 0 else f"会话命令退出码 {result.get('returncode')}",
    )


def host_login(
    cfg: RuntimeConfig,
    *,
    target: str = "mvp",
    timeout: float = 15.0,
) -> CommandResult:
    from .. import win_ui

    data = win_ui.login_host(cfg, target=target, timeout=timeout)
    data["host_state"] = _collect_host_state(cfg, target=target)
    return CommandResult(data=data, text=f"{target} login: {data}")


def host_open(
    cfg: RuntimeConfig,
    project: str,
    *,
    target: str = "mvp",
    submit: bool = True,
    timeout: float = 40.0,
    backend: str = "native",
    restart: bool = False,
) -> CommandResult:
    from .. import win_ui

    if restart:
        if not submit or backend != "native" or target != "mvp" or timeout <= 0:
            raise UsageError("--restart 需要本机 GUI、--backend native、正超时且不能与 --no-submit 合用")
        return _restart_gui_project(cfg, project, timeout)

    data = win_ui.open_project(
        cfg, project, target=target, submit=submit, timeout=timeout, backend=backend
    )
    data["host_state"] = _collect_host_state(cfg, target=target)
    return CommandResult(
        data=data,
        text=f"{target} open ({data.get('backend', backend)}): {data}",
    )


def _restart_gui_project(cfg: RuntimeConfig, project: str, timeout: float) -> CommandResult:
    """Avoid in-process DLL unload/reload. Never force exit or discard edits."""
    from .. import persist_store, win_ui

    path = cfg.resolve_project_file(project)
    _host_start_preflight(cfg, project)
    if win_ui.start_host(cfg, project=project, dry_run=True)["load_method"] != "StartProject":
        raise ConflictError("--restart 需要本机 Project 目录下的工程和 AutoRun=false 的 StartProject 配置")
    procs = win_ui.running_processes(cfg.exe_path)
    if len(procs) != 1 or hc._native_listener_pid(cfg.exe_path) != procs[0].pid:
        raise ConflictError("切换需要唯一且持有 18066 的本机 MVPlatform 进程")
    pid = procs[0].pid
    win_ui._ensure_uipi_for_procs(cfg.exe_path, procs)
    base, _ = _native_host(cfg, "native://127.0.0.1:18066")
    name, state = "组件管理器.当前工程名称", "组件管理器.工作状态"
    before = hc.get_attributes(base, [name, state])
    current = str(before.get(name) or "").strip()
    idle_states = ("1", "空闲状态", "idle")
    if not current or str(before.get(state)) not in idle_states:
        raise ConflictError("--restart 需要已加载且空闲的工程，请先核对 host native-state")
    if Path(current).stem.casefold() == path.stem.casefold():
        raise ConflictError("目标已是当前工程，无需切换")
    if persist_store.plan_path(cfg, current).exists():
        raise ConflictError("当前工程有待固化计划，请先处理后再切换")
    windows = win_ui.top_windows(pid)
    if any(v and cls == "#32770" for _, _, cls, v in windows):
        raise ConflictError("宿主存在未处理的对话框，未关闭工程")
    main = next((hwnd for hwnd, title, cls, _ in windows
                 if cls != "#32770" and "MVPlatform" in title
                 and win_ui._title_matches_project(title, Path(current))), None)
    if not main or hc._native_listener_pid(cfg.exe_path) != pid:
        raise ConflictError("主窗口与 Native 当前工程不一致，未关闭工程")
    try:
        win_ui.stop_host(cfg, timeout=timeout, expected_pid=pid)
        _host_start_preflight(cfg, project)
        data = win_ui.start_host(cfg, project=project, require_start_project=True)
        base, _ = _native_host(cfg, "native://127.0.0.1:18066")
        after = hc.get_attributes(base, [name, state])
        actual = after.get(name)
        components = hc.get_components(base)
        if (hc._native_listener_pid(cfg.exe_path) != data["pid"] or not components
                or str(after.get(state)) not in idle_states
                or str(actual).casefold() != path.name.casefold()):
            raise RuntimeFailure("重开后宿主 PID、工程名称、空闲状态或组件树校验失败")
    except Exception as exc:
        raise RuntimeFailure(
            f"已请求关闭 {current}，切换至 {path.name} 未确认：{exc}",
            partial=True, details={"previous_pid": pid, "previous_project": current, "requested": path.name,
                                   "write_state": "unknown"},
        ) from exc
    return CommandResult(
        data={**data, "opened": True, "previous_project": current, "previous_pid": pid, "transport": "native_18066",
              "components_count": len(components), "write_state": "verified"},
        text=f"已重启宿主并切换：{current} → {actual}",
    )


CAMERA_PARA_REQUIRED_KEYS: tuple[str, ...] = (
    "图像宽度",
    "图像高度",
    "图像格式",
    "触发模式",
    "触发源",
)


def camera_para_preflight(cfg: RuntimeConfig, project: str | Path) -> dict[str, Any]:
    """Static camera parameter-file preflight (never opens a camera or MVS).

    Scans top-level components for ``参数描述文件`` references, resolves them under
    ``cfg.bin_dir``, and checks the required keys.  Missing files/keys are
    warnings; callers decide whether to make them fatal (``--para-strict``).
    """
    from . import project as project_dom

    proj_path = cfg.resolve_project_file(project)
    if not proj_path.is_file():
        return {
            "project": str(proj_path),
            "files": [],
            "warnings": [f"工程文件不存在: {proj_path}"],
            "ok": False,
            "checked": 0,
            "skipped": True,
        }
    try:
        text = xs.read_text(proj_path)
        comps = xs.top_component_map(text)
        raw = project_dom._inspect_camera_para(cfg, comps, bin_dir=cfg.bin_dir)
    except Exception as exc:  # malformed project -> warning, never a hard crash here
        return {
            "project": str(proj_path),
            "files": [],
            "warnings": [f"无法静态扫描相机参数文件: {type(exc).__name__}: {exc}"],
            "ok": False,
            "checked": 0,
        }

    files: list[dict[str, Any]] = []
    for item in raw.get("files") or []:
        files.append({
            "name": item.get("para_file"),
            "path": item.get("path"),
            "exists": bool(item.get("exists")),
            "missing_keys": list(item.get("missing_keys") or []),
            "ok": bool(item.get("ok")),
            "components": list(item.get("components") or []),
            "warnings": list(item.get("warnings") or []),
        })
    warnings: list[str] = []
    for message in raw.get("warnings") or []:
        if message not in warnings:
            warnings.append(message)
    return {
        "project": str(proj_path),
        "required_keys": list(CAMERA_PARA_REQUIRED_KEYS),
        "files": files,
        "warnings": warnings,
        "ok": not warnings,
        "checked": len(files),
        "components": len(raw.get("components") or []),
    }


def _host_start_preflight(
    cfg: RuntimeConfig,
    project: str,
    *,
    para_strict: bool = False,
    strict: bool = True,
) -> dict[str, Any]:
    """Validate whether the host can launch the project.

    Structural XML errors and missing runtime DLL libraries block launch. Other
    resource gaps (for example a virtual-camera image folder that is unused by
    a real-camera project, optional config files or template companions) are
    reported as non-blocking warnings so the host can still start and expose
    its actual runtime behavior.
    """
    from . import project as project_dom

    path = cfg.resolve_project_file(project)
    validated = project_dom.project_validate(cfg, project, strict=strict, with_resources=True)
    vdata = validated.data
    structure_ok = bool(vdata.get("structure_ok", vdata.get("ok")))
    entries = list(vdata.get("resource_entries") or [])
    blocking_missing: list[str] = []
    resource_warnings: list[str] = []
    for entry in entries:
        if entry.get("status") != "required-missing":
            continue
        label = (
            f"{entry.get('component')}.{entry.get('property') or ''}: "
            f"{Path(entry.get('path')).name if entry.get('path') else entry.get('reason') or '缺失'}"
        )
        if entry.get("kind") == "library":
            blocking_missing.append(label)
        else:
            resource_warnings.append(label)
    companion = vdata.get("companion") or {}
    for item in companion.get("missing") or []:
        text = str(item)
        if text not in resource_warnings:
            resource_warnings.append(text)
    structure_errors = [
        str(e) for e in (vdata.get("errors") or [])
        if not str(e).startswith("缺少必需工程资源")
    ] if not structure_ok else []
    warnings = list(vdata.get("warnings") or [])
    for item in resource_warnings:
        msg = f"非阻塞资源缺失（不阻止启动）: {item}"
        if msg not in warnings:
            warnings.append(msg)
    if structure_errors or blocking_missing:
        errors = list(structure_errors)
        raise ValidationError(
            f"工程预检失败，拒绝启动宿主: {path.name} "
            f"(errors={len(errors)}, missing_resources={len(blocking_missing)})",
            details={
                "stage": "preflight",
                "project": str(path),
                "strict": strict,
                "with_resources": True,
                "errors": errors,
                "missing_resources": blocking_missing,
                "warnings": warnings,
                "resource_warnings": resource_warnings,
                "companion": companion,
                "readiness": vdata.get("readiness"),
            },
        )
    para = camera_para_preflight(cfg, path)
    if para_strict and para.get("warnings"):
        raise ValidationError(
            f"相机参数文件预检未通过（--para-strict）: {path.name} "
            f"({len(para['warnings'])} warning(s))",
            details={
                "stage": "preflight",
                "project": str(path),
                "strict": strict,
                "with_resources": True,
                "para_strict": True,
                "para": para,
                "warnings": para["warnings"],
                "errors": [],
                "missing_resources": [],
                "companion": companion,
                "readiness": vdata.get("readiness"),
            },
        )
    return {
        "ok": True,
        "project": str(path),
        "strict": strict,
        "with_resources": True,
        "components": (vdata.get("stats") or {}).get("components"),
        "warnings_count": len(warnings),
        "warnings": warnings[:10],
        "missing_resources": [],
        "resource_warnings": resource_warnings[:20],
        "companion_ok": bool(companion.get("ok", True)),
        "companion_warnings_count": len(companion.get("warnings") or []),
        "para": para,
    }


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
    skip_preflight: bool = False,
    para_strict: bool = False,
) -> CommandResult:
    from .. import win_ui

    preflight: dict[str, Any] | None = None
    if project and not skip_preflight:
        preflight = _host_start_preflight(cfg, project, para_strict=para_strict)
    elif project:
        preflight = {"skipped": True, "project": str(cfg.resolve_project_file(project))}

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
    if preflight is not None:
        data["preflight"] = preflight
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
        try:
            persisted = rt_dom.apply_pending_persist(cfg, active_proj)
            if persisted:
                data["persisted_plan"] = persisted
        except Exception as exc:
            data["persist_error"] = str(exc)
    data["host_state"] = _collect_host_state(cfg, target=target, url=url)
    return CommandResult(data=data, text=f"{target} stop: {data}")


def _discover_eval_sync_comp(base: str, rt_dom: Any) -> str | None:
    try:
        names = hc.get_components(base)
    except Exception:
        return None
    ordered = [n for n in names if n.startswith("检测结果综合-")] + [
        n for n in names if "相机" in n and not n.startswith("检测结果综合-")
    ]
    for cand in ordered:
        try:
            info = hc.get_component_info(base, cand, allow_duplicates=True)
            avail = {r["name"] for r in info["attributes"]}
            if any(c in avail for c in rt_dom.COUNTERS):
                return cand
        except Exception:
            continue
    return None


def host_eval(
    cfg: RuntimeConfig,
    project: str,
    *,
    attrs: list[str] | None = None,
    frames: int = 10,
    sync_comp: str | None = None,
    sync_attr: str | None = None,
    snaps: list[str] | None = None,
    tail: int = 20,
    interval: float = 0.25,
    timeout: float = 45.0,
    window_mode: str = "minimized",
    save: bool = False,
    save_report: str | None = None,
    compact: bool = False,
    wait: float = 0.0,
    shm: str | None = None,
    target: str = "mvp",
    ensure_webapi: bool = False,
) -> CommandResult:
    """Single-process closed-loop run: host start --run -> sample N frames -> snap -> logs -> host stop."""
    import json as _json
    from .. import win_ui
    from ..shm_bundle import discover_project_shm_names, is_shm_live
    from . import runtime as rt_dom

    if target != "mvp":
        raise UsageError("host eval 仅支持 target=mvp")

    parsed_snaps: list[tuple[str, str]] = []
    for raw in snaps or []:
        if ":" not in raw:
            raise UsageError(f"--snap 格式应为 组件:输出路径，收到: {raw}")
        comp_n, out_p = raw.split(":", 1)
        if not comp_n.strip() or not out_p.strip():
            raise UsageError(f"--snap 格式应为 组件:输出路径，收到: {raw}")
        parsed_snaps.append((comp_n.strip(), out_p.strip()))

    start_res: dict[str, Any] | None = None
    sample_res: dict[str, Any] | None = None
    snap_results: list[dict[str, Any]] = []
    logs_res: dict[str, Any] | None = None
    stop_res: dict[str, Any] | None = None
    eval_err: Exception | None = None
    eff_shm: str | None = None

    started = False
    host_exited_early = False
    log_offset = win_ui._log_size(cfg)
    try:
        start_res = win_ui.start_host(
            cfg,
            target=target,
            project=project,
            run=True,
            ensure_webapi=ensure_webapi,
            window_mode=window_mode,
        )
        started = True
        exe_path, _ = win_ui.target_paths(cfg, target)

        if shm is not None:
            if not shm.strip():
                raise UsageError("--shm 不能为空白")
            if shm.strip().lower() == "auto":
                cands = discover_project_shm_names(cfg, project)
                if not cands:
                    raise UsageError(f"工程 {project} 未发现 atomic-shm 共享内存脚本配置")
                eff_shm = next((c for c in cands if is_shm_live(c)), cands[0])
            else:
                eff_shm = shm.strip()
        elif not sync_comp and not sync_attr:
            cands = discover_project_shm_names(cfg, project)
            if cands:
                eff_shm = next((c for c in cands if is_shm_live(c)), cands[0])

        need_base = (bool(attrs) and not eff_shm) or any(
            not (eff_shm and (cn.lower() in ("shm", "atomic-shm", "auto") or (shm is not None and len(parsed_snaps) == 1)))
            for cn, _ in parsed_snaps
        )
        base = hc.discover_base(exe_path, timeout=2.0) if need_base else ""

        sample_keys = list(attrs or [])
        if eff_shm and (sample_keys or (shm is not None and not parsed_snaps)):
            sample_res = rt_dom.collect_shm_samples(
                eff_shm,
                sample_keys,
                frames=frames,
                interval=min(interval, 0.02) if interval == 0.25 else interval,
                timeout=timeout,
            )
        elif sample_keys:
            sample_res = rt_dom.collect_frame_samples(
                base,
                sample_keys,
                frames=frames,
                sync_comp=sync_comp,
                sync_attr=sync_attr,
                interval=interval,
                timeout=timeout,
                partial=True,
            )

        eff_sync_comp = sync_comp
        if wait > 0 and not eff_sync_comp and base:
            eff_sync_comp = _discover_eval_sync_comp(base, rt_dom)

        for comp_n, out_p in parsed_snaps:
            use_shm_snap = bool(
                eff_shm and (comp_n.lower() in ("shm", "atomic-shm", "auto") or (shm is not None and len(parsed_snaps) == 1))
            )
            try:
                if use_shm_snap:
                    s_cmd = rt_dom.snap(
                        cfg,
                        comp_n,
                        out=out_p,
                        compact=compact,
                        shm=eff_shm,
                    )
                else:
                    s_cmd = rt_dom.snap(
                        cfg,
                        comp_n,
                        out=out_p,
                        wait=wait,
                        sync_comp=eff_sync_comp,
                        compact=compact,
                        url=base,
                    )
                snap_results.append({"ok": True, "component": comp_n, **s_cmd.data})
            except Exception as exc:
                details = getattr(exc, "details", None)
                reason = ((details or {}).get("failure") or {}).get("reason") if isinstance(details, dict) else None
                if wait > 0 and not sync_comp and reason == "no_sync_counter":
                    try:
                        s_fb = rt_dom.snap(
                            cfg,
                            comp_n,
                            out=out_p,
                            wait=0.0,
                            sync_comp=None,
                            compact=compact,
                            url=base,
                        )
                        snap_results.append({
                            "ok": True,
                            "component": comp_n,
                            "sync_fallback": "no_sync_counter_found_used_wait_0",
                            **s_fb.data,
                        })
                        continue
                    except Exception as fb_exc:
                        exc = fb_exc
                err_txt = str(exc)
                if "10061" in err_txt or "积极拒绝" in err_txt:
                    host_exited_early = True
                    if not win_ui.running_processes(exe_path):
                        err_txt = f"{err_txt}（宿主进程已退出或 WebApi 已关闭，请查看 error_logs）"
                snap_results.append({"ok": False, "component": comp_n, "error": err_txt})

        if tail > 0:
            logs_res = win_ui.read_logs(
                cfg, tail=tail, errors_only=True, since_bytes=log_offset, exclude_noise=True
            )
    except Exception as exc:
        eval_err = exc
    finally:
        if started:
            try:
                stop_res = win_ui.stop_host(cfg, target=target, save=save)
            except Exception as exc:
                stop_res = {"stopped": False, "error": str(exc)}
        if logs_res is None and tail > 0:
            try:
                logs_res = win_ui.read_logs(
                    cfg, tail=tail, errors_only=True, since_bytes=log_offset, exclude_noise=True
                )
            except Exception:
                logs_res = None

    report_path: str | None = None
    full_payload: dict[str, Any] = {
        "project": Path(project).stem,
        "start": start_res,
        "sample": sample_res,
        "snaps": snap_results,
        "error_logs": (logs_res or {}).get("lines", []),
        "stop": stop_res,
    }
    if save_report:
        rp = Path(save_report).resolve()
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(_json.dumps(full_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        report_path = str(rp)

    if eval_err is not None:
        raise eval_err

    out_data: dict[str, Any] = {
        "project": Path(project).stem,
        "pid": (start_res or {}).get("pid"),
        "stopped": bool((stop_res or {}).get("stopped")),
        "sample_transport": "shm_ring" if eff_shm else "polling",
        **({"shm_name": eff_shm} if eff_shm else {}),
        "frames_collected": (sample_res or {}).get("frames_collected", 0),
        "summary": (sample_res or {}).get("summary"),
        "missing": (sample_res or {}).get("missing", []),
        "snaps": snap_results,
        "error_logs": (logs_res or {}).get("lines", [])[-10:] if compact else (logs_res or {}).get("lines", []),
        **({"host_exited_early": True} if host_exited_early else {}),
        **({"report_path": report_path} if report_path else {}),
    }
    if not compact and sample_res is not None:
        out_data["frames"] = sample_res.get("frames", [])

    lines = [
        f"host eval {Path(project).stem}: frames={out_data['frames_collected']}/{frames}, "
        f"snaps={sum(1 for s in snap_results if s.get('ok'))}/{len(snap_results)}, stopped={out_data['stopped']}"
    ]
    if sample_res:
        for k, st in sample_res["summary"]["numeric"].items():
            lines.append(f"  {k}: mean={st['mean']} sd={st['sd']} min={st['min']} max={st['max']}")
        for k, counts in sample_res["summary"]["categorical"].items():
            lines.append(f"  {k}: {counts}")
    partial_flag = bool(
        (sample_res and (sample_res.get("missing") or sample_res["frames_collected"] < frames))
        or any(not s.get("ok") for s in snap_results)
    )
    snap_failed_all = bool(parsed_snaps) and bool(snap_results) and all(not s.get("ok") for s in snap_results)
    sample_failed_all = bool(sample_keys) and frames > 0 and (sample_res is None or sample_res.get("frames_collected", 0) == 0)
    if snap_failed_all or sample_failed_all:
        reasons: list[str] = []
        if sample_failed_all:
            reasons.append(f"0/{frames} 帧有效采样")
        if snap_failed_all:
            reasons.append(f"全部 {len(snap_results)} 路抓图失败")
        return CommandResult(
            data=out_data,
            text="\n".join(lines),
            returncode=1,
            phase="runtime",
            error="host eval 失败: " + "，".join(reasons),
            partial=partial_flag,
        )
    return CommandResult(data=out_data, text="\n".join(lines), partial=partial_flag)


def host_logs(
    cfg: RuntimeConfig,
    *,
    tail: int = 50,
    errors_only: bool = False,
    day: str | None = None,
    compact: bool = False,
    exclude_noise: bool | None = None,
    include_noise: bool = False,
    since_last_session: bool = False,
) -> CommandResult:
    from .. import win_ui

    # Routine WebApi request lines are filtered by default for both the UI
    # log stream and error-only views; callers can opt into raw noise explicitly.
    eff_exclude_noise = False if include_noise else (True if exclude_noise is None else exclude_noise)
    fetch_tail = max(tail, 500) if compact else tail
    kw: dict[str, Any] = {"tail": fetch_tail, "errors_only": errors_only, "day": day}
    if eff_exclude_noise:
        kw["exclude_noise"] = True
    if since_last_session:
        kw["since_last_session"] = True
    data = win_ui.read_logs(cfg, **kw)
    if compact and data.get("lines"):
        counts: dict[str, int] = {}
        latest_line: dict[str, str] = {}
        order_rev: list[str] = []
        for ln in reversed(data["lines"]):
            norm = ln[18:].strip() if len(ln) > 20 and ln[0] in ("!", "*") else ln.strip()
            if not norm:
                continue
            counts[norm] = counts.get(norm, 0) + 1
            if norm not in latest_line:
                latest_line[norm] = ln
                order_rev.append(norm)
        deduped: list[str] = []
        for norm in reversed(order_rev):
            c = counts[norm]
            ln = latest_line[norm]
            deduped.append(f"{ln} (x{c})" if c > 1 else ln)
        if tail > 0:
            deduped = deduped[-tail:]
        data = {**data, "lines": deduped, "deduped_count": len(deduped)}
    lines = data["lines"] if data.get("exists", True) else [f"日志文件不存在: {data.get('path')}"]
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
