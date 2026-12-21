"""Strict runtime client supporting native MVP_BaseLib TCP (18066) and legacy WebApi HTTP."""

from __future__ import annotations

import base64
import binascii
import contextvars
import http.client
import io
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import native_client as nc
from .config import RuntimeConfig
from .errors import CliError, RuntimeFailure, UsageError, ValidationError
from .runtime_route import (
    Execution, RouteResolution, RoutedResult, RuntimeRoute, Target, Transport, current_route,
)

PREFIX = "/mvp/"
DEFAULT_PORT = 8090
edge_request = contextvars.ContextVar("edge_request", default=False)
monitor_owner = contextvars.ContextVar("monitor_owner", default=None)


def edge_base(exe_path, cfg, *, timeout=1.0, transport="auto"):
    """Select a read-capable endpoint before dispatch. Never retry a write."""
    ports = listening_ports_for_exe(exe_path)
    last_http_error: RuntimeFailure | None = None
    if transport != "native":
        for port in sorted(set(ports) - {nc.NATIVE_TCP_PORT}, key=lambda p: (p != DEFAULT_PORT, p)):
            try:
                base = discover_base(exe_path, port=port, timeout=timeout, cfg=cfg,
                                     route=RuntimeRoute(transport="http"))
                attrs = get_attributes(base, ["组件管理器.当前工程名称", "组件管理器.工作状态"])
                if attrs.get("组件管理器.当前工程名称") and attrs.get("组件管理器.工作状态") is not None:
                    return base
                last_http_error = RuntimeFailure("宿主未返回当前工程或工作状态")
            except RuntimeFailure as exc:
                last_http_error = exc
                continue
        if transport == "http" or os.environ.get("VCLI_NO_NATIVE") == "1":
            detail = f"（ports={ports}；{last_http_error}）" if last_http_error else f"（ports={ports}）"
            raise RuntimeFailure(
                f"{exe_path.name} 未发现可用的属性服务{detail}",
                details={"ports": ports, "last_error": str(last_http_error) if last_http_error else None},
            )
    if transport != "native" and nc.native_bridge_compatibility(cfg).get("compatible") is False:
        # The bridge ABI does not match this MVP kernel. Keep WebApi as the
        # only candidate instead of surfacing a loader/entry-point error.
        detail = (
            f"（ports={ports}；{last_http_error}）"
            if last_http_error else f"（未发现 {exe_path.name} 的监听端口，请确认客户端以管理员运行）"
        )
        raise RuntimeFailure(
            f"{exe_path.name} 未发现可用的 WebApi 服务{detail}",
            details={"ports": ports, "last_error": str(last_http_error) if last_http_error else None},
        )
    if nc.NATIVE_TCP_PORT not in ports:
        raise RuntimeFailure(f"未找到可用服务，无法确认 18066 属于 {exe_path.name}")
    return discover_base(exe_path, timeout=timeout, cfg=cfg, route=RuntimeRoute(transport="native"))


@dataclass(frozen=True)
class _ProbeTimeout:
    exe: Path
    bridge: Path | None
    pid: int
    expires: float
    health: dict[str, Any]


# One short-lived hint for resident clients. Never cache successful connections.
_native_timeout: _ProbeTimeout | None = None

ROUTES = {
    "get-components-list": {"uiLevel": 0},
    "get-component-info": {"compName": "", "uiLevel": 0},
    "get-attributes": {"attrNames": []},
    "set-attributes": {"attrNames": [], "attrVals": []},
    "get-component-image": {"attrNames": [], "outImgType": ["jpg"]},
    "execute-cmd-json": {"cmdJson": '{"cmd":"test","params":{}}'},
}


class RuntimeBase(str):
    """String-compatible discovery result carrying per-connection config/evidence."""

    def __new__(cls, value: str, *, cfg: RuntimeConfig | None = None, **evidence: Any):
        obj = super().__new__(cls, value)
        obj.cfg = cfg
        obj.evidence = evidence
        return obj


def _config(base: str, cfg: RuntimeConfig | None) -> RuntimeConfig | None:
    return cfg if cfg is not None else getattr(base, "cfg", None)


def transport_info(base: str) -> dict[str, Any]:
    native = nc.is_native_url(base)
    return {
        "transport": "native" if native else "http",
        "source": "native_live" if native else "webapi_live",
        "fallback": False,
        **getattr(base, "evidence", {}),
    }


def base_of(port: int) -> str:
    return f"http://127.0.0.1:{port}{PREFIX}"


def normalize_url(url: str) -> str:
    return url if url.endswith("/") else url + "/"


def _netstat_listening_endpoints(pids: set[int]) -> list[dict[str, Any]]:
    """Windows fallback for environments where per-process net_connections is denied."""
    if os.name != "nt" or not pids:
        return []
    import subprocess

    try:
        proc = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True, text=True, encoding="mbcs", errors="replace", timeout=3,
        )
    except Exception:
        return []
    endpoints: list[dict[str, Any]] = []
    for raw in (proc.stdout or "").splitlines():
        parts = raw.split()
        if len(parts) < 5 or not parts[0].upper().startswith("TCP"):
            continue
        if parts[3].upper() != "LISTENING":
            continue
        try:
            pid = int(parts[4])
        except ValueError:
            continue
        if pid not in pids:
            continue
        local = parts[1]
        if ":" not in local:
            continue
        address, port_text = local.rsplit(":", 1)
        try:
            port = int(port_text)
        except ValueError:
            continue
        address = address.strip("[]")
        endpoints.append({"pid": pid, "process": None, "address": address, "port": port})
    return endpoints


def listening_endpoints_for_exe(exe_path: Path) -> list[dict[str, Any]]:
    """Return listening endpoint evidence for only the configured host executable.

    Port 80 is a valid WebApi port (some production projects use it), so no
    privileged-port filtering is applied.  On Windows ``Process.net_connections``
    can fail for an elevated/other-session host while the process itself is
    visible; fall back to the global connection table and ``netstat -ano`` so
    discovery still sees the host's listening port.
    """
    import psutil

    target = os.path.normcase(str(exe_path.resolve()))
    matched: list[tuple[int, str]] = []
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            actual_exe = proc.info.get("exe")
            if not actual_exe or os.path.normcase(str(Path(actual_exe).resolve())) != target:
                continue
            matched.append((int(proc.info.get("pid") or 0), str(proc.info.get("name") or "")))
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            continue
    pids = {pid for pid, _ in matched if pid}
    names = {pid: name for pid, name in matched}
    endpoints: list[dict[str, Any]] = []

    def add(pid: Any, address: Any, port: Any) -> None:
        try:
            port_int = int(port)
            pid_int = int(pid) if pid is not None else None
        except (TypeError, ValueError):
            return
        if port_int <= 0 or port_int > 65535 or pid_int not in pids:
            return
        endpoints.append({
            "pid": pid_int,
            "process": names.get(pid_int),
            "address": str(address) if address else None,
            "port": port_int,
        })

    if pids:
        for proc in psutil.process_iter(["pid", "name", "exe"]):
            try:
                if int(proc.info.get("pid") or 0) not in pids:
                    continue
                for conn in proc.net_connections(kind="inet"):
                    if conn.status == psutil.CONN_LISTEN and conn.laddr:
                        add(proc.info.get("pid"), conn.laddr.ip, conn.laddr.port)
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                continue
        if not endpoints:
            try:
                for conn in psutil.net_connections(kind="inet"):
                    if conn.pid in pids and conn.status == psutil.CONN_LISTEN and conn.laddr:
                        add(conn.pid, conn.laddr.ip, conn.laddr.port)
            except (psutil.AccessDenied, OSError):
                pass
        if not endpoints:
            for item in _netstat_listening_endpoints(pids):
                add(item.get("pid"), item.get("address"), item.get("port"))
    unique = {(e["pid"], e["port"], e["address"]): e for e in endpoints}
    return sorted(unique.values(), key=lambda item: (item.get("port", 0), item.get("address") or ""))


def listening_ports_for_exe(exe_path: Path) -> list[int]:
    """Return TCP listening ports belonging ONLY to the configured MVPlatform.exe path."""
    return sorted({int(item["port"]) for item in listening_endpoints_for_exe(exe_path)})


_KEEPALIVE = threading.local()


def _keepalive_pool() -> dict[tuple[str, int], http.client.HTTPConnection]:
    conns = getattr(_KEEPALIVE, "conns", None)
    if not isinstance(conns, dict):
        conns = {}
        _KEEPALIVE.conns = conns
    return conns


def _close_keepalive(key: tuple[str, int] | None = None) -> None:
    conns = getattr(_KEEPALIVE, "conns", None)
    if not isinstance(conns, dict):
        return
    keys = [key] if key is not None else list(conns)
    for item in keys:
        conn = conns.pop(item, None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def _post_json_keepalive(url: str, body: bytes, timeout: float) -> tuple[int, bytes]:
    parsed = urllib.parse.urlsplit(url)
    key = (str(parsed.hostname or "").lower(), int(parsed.port or 80))
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    conns = _keepalive_pool()
    last_error: Exception | None = None
    for attempt in (0, 1):
        existing = conns.get(key)
        conn = existing
        if conn is None:
            conn = http.client.HTTPConnection(key[0], key[1], timeout=timeout)
            conns[key] = conn
        try:
            owner = monitor_owner.get()
            if conn.sock is None and owner is not None and key[1] not in listening_ports_for_exe(owner):
                _close_keepalive(key)
                raise RuntimeFailure("监测端口已不属于当前实例，请重新连接")
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            conn.request(
                "POST", target, body=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, */*",
                    "Connection": "keep-alive",
                },
            )
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            if str(resp.getheader("Connection") or "").lower() == "close":
                _close_keepalive(key)
            return status, raw
        except (http.client.HTTPException, OSError, socket.timeout) as exc:
            last_error = exc
            _close_keepalive(key)
            # Only a reused keep-alive socket is safely retried; these calls
            # are read-only get-attributes requests.
            if existing is not None and attempt == 0 and monitor_owner.get() is None:
                continue
            break
    raise last_error or RuntimeFailure("WebApi keep-alive request failed")


def post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout: float = 3.0,
    expect_json: bool = True,
    route: RuntimeRoute | None = None,
    keepalive: bool = False,
) -> tuple[int, Any]:
    requested = route if route is not None else current_route()
    if not isinstance(requested, RuntimeRoute):
        raise UsageError("route 必须为 RuntimeRoute")
    if requested.transport == Transport.NATIVE:
        # An explicitly native route must be dispatched by the native executor;
        # never let an HTTP request escape to the network under that policy.
        raise RuntimeFailure(
            "显式 transport=native 禁止 HTTP 请求（应由 native 执行层处理）",
            details={
                "code": "ROUTE_TRANSPORT_MISMATCH",
                "transport": "http",
                "fallback": False,
                "routing": RouteResolution(requested).to_dict(),
            },
        )
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if keepalive and url.lower().startswith("http://"):
        try:
            status, raw = _post_json_keepalive(url, body, timeout)
        except (http.client.HTTPException, OSError, socket.timeout) as exc:
            raise RuntimeFailure(f"无法连接 WebApi ({url}): {exc}") from exc
        if status >= 400:
            detail = raw.decode("utf-8", errors="replace").strip()
            raise RuntimeFailure(
                f"HTTP {status} {url}: {detail[:400] or '(空响应体)'}",
                details={"http_status": status, "url": url, "body": detail[:400], "transport": "http"},
            )
    else:
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, */*")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise RuntimeFailure(
                f"HTTP {exc.code} {url}: {detail[:400] or '(空响应体)'}",
                details={"http_status": exc.code, "url": url, "body": detail[:400], "transport": "http"},
            ) from exc
        except (urllib.error.URLError, http.client.HTTPException, socket.timeout, OSError) as exc:
            raise RuntimeFailure(f"无法连接 WebApi ({url}): {exc}") from exc

    if not raw:
        if expect_json:
            raise RuntimeFailure(f"WebApi 返回空响应体（预期 JSON）: {url}")
        return status, ""

    text = raw.decode("utf-8", errors="replace")
    if not expect_json:
        return status, text.strip()
    try:
        return status, json.loads(text)
    except ValueError as exc:
        raise RuntimeFailure(f"WebApi 返回非 JSON 内容: {text[:200]!r}") from exc


def _http_route(route: RuntimeRoute | None) -> RouteResolution:
    """Resolve the HTTP adapter without launching another executor."""
    requested = route if route is not None else current_route()
    pending = RouteResolution(requested)
    if (
        requested.transport == Transport.NATIVE
        or requested.execution not in (Execution.AUTO, Execution.DIRECT)
        or requested.target not in (Target.AUTO, Target.HOST)
    ):
        raise RuntimeFailure(
            "HTTP 客户端仅支持 transport=auto/http, execution=direct, target=host",
            details={"routing": pending.to_dict()},
        )
    reason = (
        "HTTP 客户端不具备 native 能力，按兼容策略选择 http"
        if requested.transport == Transport.AUTO else None
    )
    return RouteResolution(
        requested, RuntimeRoute(Transport.HTTP, Execution.DIRECT, Target.HOST), reason
    )


def post_json_routed(
    url: str,
    payload: dict[str, Any],
    *,
    route: RuntimeRoute | None = None,
    timeout: float = 3.0,
    expect_json: bool = True,
) -> RoutedResult[tuple[int, Any]]:
    """Return the legacy HTTP result together with explicit routing evidence."""
    routing = _http_route(route)
    try:
        value = post_json(url, payload, timeout=timeout, expect_json=expect_json)
    except CliError as exc:
        exc.details["routing"] = routing.to_dict()
        raise
    return RoutedResult(value, routing)


def discover_base_routed(
    exe_path: Path | None = None,
    *,
    route: RuntimeRoute | None = None,
    url: str | None = None,
    port: int | None = None,
    timeout: float = 1.2,
    cfg: RuntimeConfig | None = None,
) -> RoutedResult[str]:
    """Discover using the legacy adapter and retain requested/actual routing."""
    routing = _http_route(route)
    try:
        kwargs: dict[str, Any] = {"url": url, "port": port, "timeout": timeout}
        if cfg is not None:
            kwargs["cfg"] = cfg
        if route is not None:
            kwargs["route"] = route
        base = discover_base(exe_path, **kwargs)
    except CliError as exc:
        exc.details["routing"] = routing.to_dict()
        raise
    return RoutedResult(base, routing)


def _actual_route(requested: RuntimeRoute, transport: Transport) -> RuntimeRoute:
    """Build the concrete route while preserving explicitly requested dimensions."""
    execution = requested.execution if requested.execution != Execution.AUTO else Execution.DIRECT
    target = requested.target if requested.target != Target.AUTO else Target.HOST
    return RuntimeRoute(transport, execution, target)


def _route_failure(
    message: str,
    requested: RuntimeRoute,
    *,
    details: dict[str, Any] | None = None,
    code: str | None = None,
    transport: str | None = None,
) -> RuntimeFailure:
    """RuntimeFailure whose details always carry the requested routing evidence."""
    payload: dict[str, Any] = dict(details or {})
    payload.setdefault("fallback", False)
    if code is not None:
        payload.setdefault("code", code)
    if transport is not None:
        payload.setdefault("transport", transport)
    payload["routing"] = RouteResolution(requested).to_dict()
    return RuntimeFailure(message, details=payload)


def native_failure_hint(health: dict[str, Any] | None) -> str:
    error = (health or {}).get("error") or {}
    if error.get("code") == "BRIDGE_TIMEOUT":
        stage = f"（阶段：{error['bridge_stage']}）" if error.get("bridge_stage") else ""
        return f"；18066 TCP 已连接，但原生协议探针超时{stage}。请核对宿主与 DLL"
    if error.get("code") == "NATIVE_TCP_UNAVAILABLE":
        return "；18066 端口不可达"
    if error.get("code") == "BRIDGE_NOT_FOUND":
        return "；未找到 mvp_bridge.exe"
    return ""


def _native_listener_pid(exe_path: Path) -> int | None:
    return next((ep.get("pid") for ep in listening_endpoints_for_exe(exe_path)
                 if ep["port"] == nc.NATIVE_TCP_PORT), None)


def work_state_is_running(value: Any) -> bool:
    return str(value or "").strip().casefold() in {"2", "working", "正在运行"}


def discover_base(
    exe_path: Path | None = None,
    *,
    url: str | None = None,
    port: int | None = None,
    timeout: float = 1.2,
    cfg: RuntimeConfig | None = None,
    route: RuntimeRoute | None = None,
) -> str:
    """Discover a runtime base honoring the requested transport contract.

    - ``http``: never probes native; only HTTP discovery is attempted.
    - ``native``: only the native backend is attempted; no HTTP fallback.
    - ``auto``: legacy native-first/HTTP-fallback policy with explicit evidence.
    - ``target=sandbox`` is unsupported by this client and fails before I/O.
    - ``execution`` never affects dispatch here; it is carried as evidence only.
    """
    requested = route if route is not None else current_route()
    if not isinstance(requested, RuntimeRoute):
        raise UsageError("route 必须为 RuntimeRoute")
    if requested.target == Target.SANDBOX:
        raise _route_failure(
            "HTTP/原生发现客户端不支持 target=sandbox（沙盒由 CLI/daemon 执行层分发）",
            requested,
            code="ROUTE_TARGET_UNSUPPORTED",
            transport="http",
        )

    cfg = cfg or RuntimeConfig.load(bin_dir=exe_path.parent if exe_path else None)
    exe_path = exe_path or cfg.exe_path
    transport = requested.transport
    if edge_request.get() and transport == Transport.AUTO and not url and port is None:
        return edge_base(exe_path, cfg, timeout=timeout)

    def native_base(health: dict[str, Any], host: str = "127.0.0.1") -> RuntimeBase:
        resolution = RouteResolution(requested, _actual_route(requested, Transport.NATIVE))
        return RuntimeBase(
            f"native://{host}:{nc.NATIVE_TCP_PORT}", cfg=cfg,
            native_health=health, routing=resolution.to_dict(),
        )

    if url and nc.is_native_url(url):
        if transport == Transport.HTTP:
            raise _route_failure(
                "显式 transport=http 不支持 native:// URL",
                requested,
                code="ROUTE_TRANSPORT_MISMATCH",
                transport="http",
            )
        host = nc.parse_native_host(url)
        health = nc.native_health(cfg, host=host, probe=True, timeout=timeout, route=requested)
        if not health["native_online"]:
            raise _route_failure(
                "原生内核探测失败" + native_failure_hint(health),
                requested,
                details={"native_health": health},
                code="NATIVE_PROBE_FAILED",
                transport="native",
            )
        return native_base(health, host)

    if url:
        if transport == Transport.NATIVE:
            raise _route_failure(
                "显式 transport=native 不支持 HTTP URL",
                requested,
                code="ROUTE_TRANSPORT_MISMATCH",
                transport="native",
            )
        resolution = RouteResolution(requested, _actual_route(requested, Transport.HTTP))
        return RuntimeBase(
            normalize_url(url), cfg=cfg, routing=resolution.to_dict(),
        )

    if transport == Transport.NATIVE:
        # Explicit native ignores VCLI_NO_NATIVE: the caller asked for it.
        health = nc.native_health(cfg, probe=True, timeout=timeout, route=requested)
        if not health["native_online"]:
            raise _route_failure(
                "原生内核不可用（显式 transport=native 禁止回退 HTTP）" + native_failure_hint(health),
                requested,
                details={"native_health": health},
                code="NATIVE_UNAVAILABLE",
                transport="native",
            )
        return native_base(health)

    ports = [port] if port is not None else listening_ports_for_exe(exe_path)
    probe_native = (
        transport == Transport.AUTO
        and port is None
        and os.environ.get("VCLI_NO_NATIVE") != "1"
    )
    global _native_timeout
    health = None
    cached_timeout = False
    hint = _native_timeout
    if (probe_native and hint and time.monotonic() < hint.expires
            and exe_path == hint.exe and nc.find_native_bridge(cfg) == hint.bridge
            and any(p != nc.NATIVE_TCP_PORT for p in ports)
            and _native_listener_pid(exe_path) == hint.pid):
        # Only use this hint if a fresh HTTP component-list read succeeds.
        health = {**hint.health, "probed": False, "cached_timeout": True}
        cached_timeout = True
    elif probe_native:
        # Probe the protocol, not just TCP; an unrelated listening socket is not MVP.
        health = nc.native_health(cfg, probe=True, timeout=timeout, route=requested)
        if health["native_online"]:
            return native_base(health)

    fallback_reason = "native_probe_failed" if health is not None else None
    last_http_error: str | None = None
    for p in ports:
        if p == nc.NATIVE_TCP_PORT:
            continue
        base = base_of(p)
        try:
            _st, data = post_json(base + "get-components-list", ROUTES["get-components-list"], timeout=timeout)
        except RuntimeFailure as exc:
            last_http_error = f"{base}: {exc}"
            continue
        if isinstance(data, dict) and isinstance(data.get("compNames"), list):
            if (not cached_timeout and health and
                    (health.get("error") or {}).get("code") == "BRIDGE_TIMEOUT"):
                pid = _native_listener_pid(exe_path)
                if pid:
                    _native_timeout = _ProbeTimeout(exe_path, nc.find_native_bridge(cfg), pid, time.monotonic() + 5, health)
            resolution = RouteResolution(
                requested, _actual_route(requested, Transport.HTTP), fallback_reason
            )
            evidence: dict[str, Any] = {"routing": resolution.to_dict()}
            if health is not None:
                evidence.update({
                    "requested_transport": "native", "actual_transport": "http",
                    "fallback": True, "fallback_reason": fallback_reason,
                    "native_health": health,
                })
            return RuntimeBase(base, cfg=cfg, **evidence)
    if cached_timeout:
        # The HTTP fallback disappeared: re-probe immediately rather than
        # treating stale evidence as a current protocol failure.
        _native_timeout = None
        health = nc.native_health(cfg, probe=True, timeout=timeout, route=requested)
        if health["native_online"]:
            return native_base(health)
    try:
        endpoint_evidence = listening_endpoints_for_exe(exe_path)
    except Exception:
        endpoint_evidence = []
    detail_text = f"；最后错误: {last_http_error}" if last_http_error else ""
    raise _route_failure(
        f"未发现 {exe_path} 可用的原生内核或 WebApi（ports={ports}）"
        + native_failure_hint(health) + detail_text,
        requested,
        details={
            "native_health": health, "ports": ports, "endpoints": endpoint_evidence,
            **({"last_error": last_http_error} if last_http_error else {}),
        },
        code="HOST_NOT_FOUND",
    )


def get_components(base: str) -> list[str]:
    if nc.is_native_url(base):
        return nc.get_components(_config(base, None), host=nc.parse_native_host(base))
    _st, data = post_json(base + "get-components-list", ROUTES["get-components-list"])
    if not isinstance(data, dict) or not isinstance(data.get("compNames"), list):
        raise RuntimeFailure("get-components-list 响应缺少 compNames 数组")
    names = data["compNames"]
    if any(not isinstance(item, str) or not item for item in names):
        raise RuntimeFailure("get-components-list 返回非法组件名")
    return list(names)


def get_component_info(base: str, comp: str, *, allow_duplicates: bool = False,
                       metadata_only: bool = False) -> dict[str, Any]:
    """Return strict normalized schema for one runtime component."""
    if nc.is_native_url(base):
        health = getattr(base, "evidence", {}).get("native_health") or {}
        caps = health.get("capabilities") or {}
        use_catalog = metadata_only and caps.get("catalog") is True and str(
            health.get("bridge_version", "")
        ).startswith("vcli-mvp-bridge-")
        if not use_catalog and caps.get("attrs") is False:
            raise RuntimeFailure("当前 bridge 不支持 attrs", code="BRIDGE_CAPABILITY_UNAVAILABLE")
        info = nc.get_component_info(_config(base, None), comp, host=nc.parse_native_host(base),
                                     metadata_only=use_catalog)
        attrs: list[dict[str, Any]] = []
        dups: list[str] = []
        seen: set[str] = set()
        for row in info["attributes"]:
            name = row["name"]
            if name in seen:
                if not allow_duplicates:
                    raise RuntimeFailure("native attrs 含重复属性名")
                if name not in dups:
                    dups.append(name)
                continue
            seen.add(name)
            attrs.append(row)
        return {
            "component": comp,
            "describe": info.get("describe", ""),
            "attributes": attrs,
            "by_name": {row["name"]: row for row in attrs},
            "duplicate_names": dups,
        }
    _st, data = post_json(
        base + "get-component-info",
        dict(ROUTES["get-component-info"], compName=comp),
    )
    if not isinstance(data, dict):
        raise RuntimeFailure("get-component-info 响应必须是 JSON 对象")
    names = data.get("attrNames")
    if not isinstance(names, list) or any(not isinstance(n, str) or not n for n in names):
        raise RuntimeFailure("get-component-info attrNames 必须是非空字符串数组")

    cols: dict[str, list[Any]] = {}
    for key in ("attrVals", "attrTypes", "attrRanges"):
        arr = data.get(key)
        if not isinstance(arr, list) or len(arr) != len(names):
            raise RuntimeFailure(f"get-component-info {key} 缺失或与 attrNames 长度不一致")
        cols[key] = arr

    dups: list[str] = []
    seen: set[str] = set()
    attributes: list[dict[str, Any]] = []
    for idx, name in enumerate(names):
        if name in seen:
            if not allow_duplicates:
                raise RuntimeFailure("get-component-info attrNames 含重复属性名")
            if name not in dups:
                dups.append(name)
            continue
        seen.add(name)
        attributes.append(
            {
                "name": name,
                "value": cols["attrVals"][idx],
                "type": cols["attrTypes"][idx],
                "range": cols["attrRanges"][idx],
            }
        )
    return {
        "component": comp,
        "describe": data.get("compDescribe", ""),
        "attributes": attributes,
        "by_name": {row["name"]: row for row in attributes},
        "duplicate_names": dups,
    }


def get_attributes(base: str, attr_names: list[str], *, keepalive: bool = False) -> dict[str, Any]:
    if not attr_names:
        return {}
    if nc.is_native_url(base):
        res = nc.get_attr_values(_config(base, None), attr_names, host=nc.parse_native_host(base), partial=False)
        return dict(res["values"])
    _st, data = post_json(
        base + "get-attributes",
        dict(ROUTES["get-attributes"], attrNames=attr_names),
        keepalive=keepalive,
    )
    if not isinstance(data, dict) or not isinstance(data.get("attrVals"), list):
        raise RuntimeFailure("get-attributes 响应必须包含 attrVals 数组")
    vals = data["attrVals"]
    if "attrNames" in data:
        names = data["attrNames"]
        if not isinstance(names, list) or len(names) != len(vals):
            raise RuntimeFailure("get-attributes attrNames 与 attrVals 长度不匹配")
        if names != attr_names:
            raise RuntimeFailure("get-attributes attrNames 与请求顺序/内容不一致")
        return dict(zip(names, vals))
    if len(vals) != len(attr_names):
        raise RuntimeFailure(
            f"get-attributes 无名数组长度不匹配: 请求 {len(attr_names)} 个，返回 {len(vals)} 个"
        )
    return dict(zip(attr_names, vals))


def _is_attribute_missing_error(exc: RuntimeFailure) -> bool:
    """Only an explicit 404 is evidence that a specific attribute is absent.

    Timeouts, connection resets, 500s and malformed payloads are transport or
    server failures and must never be silently converted into "missing".
    """
    details = getattr(exc, "details", {}) or {}
    return int(details.get("http_status") or 0) == 404


def get_attributes_partial(base: str, attr_names: list[str], *, keepalive: bool = False) -> dict[str, Any]:
    """Best-effort get-attributes using native 18066 or binary split when HTTP rejects a missing key."""
    if not attr_names:
        return {"values": {}, "missing": [], "errors": {}, "probe_count": 0}
    if nc.is_native_url(base):
        res = nc.get_attr_values(_config(base, None), attr_names, host=nc.parse_native_host(base), partial=True)
        errs = {k: "原生内核未返回该属性" for k in res["missing"]}
        return {"values": res["values"], "missing": res["missing"], "errors": errs,
                "transport": "native", "probe_count": 1}
    values: dict[str, Any] = {}
    missing: list[str] = []
    errors: dict[str, str] = {}
    probe_count = 0

    def _probe(chunk: list[str]) -> None:
        nonlocal probe_count
        probe_count += 1
        try:
            values.update(get_attributes(base, chunk, keepalive=keepalive))
            return
        except RuntimeFailure as exc:
            if not _is_attribute_missing_error(exc):
                raise
            if len(chunk) == 1:
                key = chunk[0]
                values[key] = None
                missing.append(key)
                errors[key] = str(exc)
                return
            mid = len(chunk) // 2
            _probe(chunk[:mid])
            _probe(chunk[mid:])

    _probe(list(attr_names))
    ordered_values = {k: values.get(k) for k in attr_names}
    for k in attr_names:
        if ordered_values.get(k) is None and k not in missing:
            missing.append(k)
            errors.setdefault(k, "get-attributes 未返回该属性")
    return {"values": ordered_values, "missing": missing, "errors": errors,
            "transport": "http", "probe_count": probe_count}


def _finite_number(value: str) -> bool:
    try:
        num = float(value)
        return num == num and abs(num) != float("inf")
    except (TypeError, ValueError):
        return False


def strict_value_error(value: str, meta: dict[str, Any]) -> str | None:
    type_id = meta.get("type")
    raw_range = str(meta.get("range") or "")
    text = str(value).strip()
    if type_id in (5, 10):
        if text.lower() not in ("true", "false", "1", "0"):
            return "布尔属性应为 true/false/1/0"
    elif type_id == 1:
        if not re.fullmatch(r"[+-]?\d+", text):
            return "整数属性应为十进制整数"
    elif type_id == 3:
        if not _finite_number(text):
            return "数值属性应为有限数字"
    elif type_id in (100, 101):
        num = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
        pat = rf"\(\s*{num}\s*,\s*{num}\s*\)(?:,\(\s*{num}\s*,\s*{num}\s*\)|,\s*{num})?"
        if not re.fullmatch(pat, text):
            return "坐标属性格式无法解析"
        coords = re.findall(num, text)
        if any(not _finite_number(c) for c in coords):
            return "坐标属性必须为有限数字"

    if raw_range and ";" in raw_range and type_id in (4, 9):
        choices = [x for x in raw_range.split(";") if x != ""]
        if choices and text not in choices:
            return f"值不在枚举范围内: {raw_range}"
    return None


def values_equal(expected: Any, actual: Any) -> bool:
    if expected == actual:
        return True
    if expected is None or actual is None:
        return False
    norm = {"true": "1", "false": "0"}
    left = norm.get(str(expected).strip().lower(), str(expected).strip())
    right = norm.get(str(actual).strip().lower(), str(actual).strip())
    if left == right:
        return True
    try:
        return abs(float(left) - float(right)) < 1e-9
    except ValueError:
        return False


def set_attributes_verified(
    base: str,
    pairs: list[tuple[str, str]],
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Validate (if strict), POST set-attributes, and verify via independent readback."""
    if not pairs:
        raise ValidationError("未提供任何属性写入项")

    if strict:
        by_comp: dict[str, list[tuple[str, str]]] = {}
        for full_name, val in pairs:
            if "." not in full_name:
                raise ValidationError(f"属性名必须为 组件.属性 格式: {full_name}")
            comp, attr = full_name.split(".", 1)
            by_comp.setdefault(comp, []).append((attr, val))
        errors_found: list[str] = []
        for comp, items in by_comp.items():
            schema = get_component_info(base, comp, metadata_only=True)["by_name"]
            for attr, val in items:
                meta = schema.get(attr)
                if meta is None:
                    errors_found.append(f"{comp}.{attr}: 属性不存在")
                else:
                    reason = strict_value_error(val, meta)
                    if reason:
                        errors_found.append(f"{comp}.{attr}: {reason}")
        if errors_found:
            raise ValidationError("严格属性预检失败: " + "; ".join(errors_found))

    names = [k for k, _ in pairs]
    vals = [v for _, v in pairs]
    if nc.is_native_url(base):
        host = nc.parse_native_host(base)
        updates = dict(zip(names, vals))
        res = nc.set_attributes(_config(base, None), updates, host=host)
        if res["failed"]:
            raise ValidationError(
                f"原生内核属性写入失败: {', '.join(res['failed'])}",
                details={"server": res},
            )
        # The setter's echoed values are not independent evidence. Read the
        # values back through a separate get call before reporting success.
        try:
            readback_res = nc.get_attr_values(
                _config(base, None), names, host=host, partial=False
            )
        except RuntimeFailure as exc:
            raise ValidationError(
                "原生内核写入后独立读回失败: " + str(exc),
                details={"server": res, "readback_error": exc.details},
                partial=True,
            ) from exc
        readback = dict(readback_res["values"])
        status = 200
        text = "OK"
    else:
        status, text = post_json(
            base + "set-attributes",
            dict(ROUTES["set-attributes"], attrNames=names, attrVals=vals),
            timeout=5.0,
            expect_json=False,
        )
        if text.strip().upper() != "OK":
            raise ValidationError(
                f"set-attributes 未确认成功 (HTTP {status}): {text[:300]!r}",
                details={"server": {"status": status, "text": text}},
            )
        readback = get_attributes(base, names)
    writes: list[dict[str, Any]] = []
    diffs: list[str] = []
    for name, req_val in pairs:
        got = readback.get(name)
        same = got is not None and values_equal(req_val, got)
        writes.append({"attribute": name, "requested": req_val, "readback": got, "consistent": same})
        if not same:
            diffs.append(f"{name}: requested={req_val!r}, readback={got!r}")

    if diffs:
        raise ValidationError(
            "set-attributes 返回 OK，但读回校验不一致: " + "; ".join(diffs),
            details={
                "server": {"status": status, "text": text},
                "writes": writes,
                "readback_source": "independent_get" if nc.is_native_url(base) else "get-attributes",
                "transport": "native" if nc.is_native_url(base) else "http",
            },
            partial=True,
        )
    return {"base": base, "server": {"status": status, "text": text}, "writes": writes,
            "readback_source": "independent_get" if nc.is_native_url(base) else "get-attributes",
            "transport": "native" if nc.is_native_url(base) else "http"}


@dataclass(frozen=True)
class ImagePayload:
    attribute: str
    width: int
    height: int
    img_type: str
    raw_bytes: bytes
    shapes: dict[str, Any] | None = None
    source: str = "webapi_component_image"
    atomic: bool = False
    sync_status: str = "unverified"


def get_image(
    base: str,
    qualified_attr: str,
    out_fmt: str = "jpg",
    *,
    full_shape: bool = False,
    shape_only: bool = False,
) -> ImagePayload | None:
    """Fetch one image attribute via native TCP 18066 or WebApi HTTP."""
    if nc.is_native_url(base):
        from PIL import Image

        comp = qualified_attr.split(".", 1)[0]
        raw_png, meta = nc.snap_component_image(
            _config(base, None),
            comp,
            host=nc.parse_native_host(base),
            full_shape=full_shape,
            shape_only=shape_only,
        )
        raw_bytes = raw_png
        fmt_low = "shape" if shape_only else out_fmt.strip().lower()
        if not shape_only and fmt_low in ("jpg", "jpeg"):
            with Image.open(io.BytesIO(raw_png)) as im:
                buf = io.BytesIO()
                im.convert("RGB").save(buf, format="JPEG", quality=92)
                raw_bytes = buf.getvalue()
        return ImagePayload(
            attribute=qualified_attr,
            width=int(meta.get("width") or 0),
            height=int(meta.get("height") or 0),
            img_type=fmt_low,
            raw_bytes=raw_bytes,
            shapes=meta.get("shapes") if isinstance(meta.get("shapes"), dict) else None,
            source="native_component_result",
            atomic=bool(meta.get("atomic")),
            sync_status=str(meta.get("sync_status") or "component_result"),
        )
    if shape_only:
        raise ValidationError(
            "HTTP WebApi 不支持 --shape-only，请连接原生 18066 内核",
            code="NATIVE_SHAPE_UNSUPPORTED",
            transport="http_webapi",
            source="webapi_component_image",
        )
    _st, data = post_json(
        base + "get-component-image",
        {"attrNames": [qualified_attr], "outImgType": [out_fmt]},
        timeout=6.0,
    )
    if not isinstance(data, dict):
        raise RuntimeFailure("get-component-image 响应必须是 JSON 对象")
    required_keys = ("attrNames", "imgWidth", "imgHeight", "imgData")
    for key in required_keys:
        if not isinstance(data.get(key), list):
            raise RuntimeFailure(f"get-component-image 响应缺少数组字段 {key}")

    names = data["attrNames"]
    if not names:
        return None
    lengths = {len(data[key]) for key in required_keys}
    if len(lengths) != 1:
        raise RuntimeFailure("get-component-image 响应数组长度不一致")
    if qualified_attr not in names:
        raise RuntimeFailure(f"get-component-image 未返回请求属性 {qualified_attr}")

    idx = names.index(qualified_attr)
    try:
        width = int(data["imgWidth"][idx])
        height = int(data["imgHeight"][idx])
    except (TypeError, ValueError) as exc:
        raise RuntimeFailure(f"get-component-image 返回非法图像尺寸: {exc}") from exc
    if width <= 0 or height <= 0:
        raise RuntimeFailure(f"get-component-image 返回非正图像尺寸: {width}x{height}")

    encoded = data["imgData"][idx]
    if not isinstance(encoded, str) or not encoded.strip():
        return None
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RuntimeFailure(f"get-component-image 返回非法 Base64: {exc}") from exc
    if not raw:
        return None

    raw_types = data.get("imgType")
    img_type = str(raw_types[idx]) if isinstance(raw_types, list) and idx < len(raw_types) and raw_types[idx] else out_fmt
    return ImagePayload(
        attribute=qualified_attr,
        width=width,
        height=height,
        img_type=img_type,
        raw_bytes=raw,
    )


def execute_cmd_json(base: str, cmd_json: str | dict[str, Any]) -> dict[str, Any]:
    """Call /mvp/execute-cmd-json and unwrap double-JSON-encoded payloads automatically."""
    if nc.is_native_url(base):
        # Never hand a native:// URL to urllib; native command dispatch is not
        # implemented yet and must be reported explicitly.
        raise RuntimeFailure(
            "原生 transport 暂不支持 attr cmd（MVP_ComponentCommand 未接入）",
            details={"code": "NATIVE_COMMAND_UNSUPPORTED", "transport": "native", "fallback": False},
        )
    raw_cmd = cmd_json if isinstance(cmd_json, str) else json.dumps(cmd_json, ensure_ascii=False)
    status, data = post_json(
        base + "execute-cmd-json",
        {"cmdJson": raw_cmd},
        timeout=6.0,
        expect_json=False,
    )
    decoded: Any = data
    for _ in range(3):
        if isinstance(decoded, str):
            stripped = decoded.strip()
            if stripped.startswith(("{", "[", '"')):
                try:
                    decoded = json.loads(stripped)
                    continue
                except ValueError:
                    pass
        break
    return {
        "base": base,
        "status": status,
        "cmd": raw_cmd,
        "raw": data,
        "result": decoded,
    }
