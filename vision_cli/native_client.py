"""Native MVP_BaseLib.dll bridge runner (local headless kernel & TCP 18066 client)."""

from __future__ import annotations

import functools
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from .config import ASSET_ROOT, HARNESS_ROOT, RuntimeConfig
from .errors import RuntimeFailure, UsageError
from .runtime_route import RouteResolution, RuntimeRoute, Transport, current_route

NATIVE_TCP_PORT = 18066
NATIVE_URL_PREFIX = "native://"


def _check_native_route(route: RuntimeRoute | None) -> RuntimeRoute:
    """Fail before any socket/subprocess work when HTTP was explicitly chosen."""
    requested = route if route is not None else current_route()
    if not isinstance(requested, RuntimeRoute):
        raise UsageError("route 必须为 RuntimeRoute")
    if requested.transport == Transport.HTTP:
        raise RuntimeFailure(
            "显式 transport=http 禁止调用原生内核",
            details={
                "code": "ROUTE_TRANSPORT_MISMATCH",
                "transport": "native",
                "fallback": False,
                "routing": RouteResolution(requested).to_dict(),
            },
        )
    return requested


def is_native_url(url: str | None) -> bool:
    return bool(url and str(url).strip().lower().startswith(NATIVE_URL_PREFIX))


def parse_native_host(url: str | None) -> str:
    raw = (url or "").strip()
    if raw.lower().startswith(NATIVE_URL_PREFIX):
        rest = raw[len(NATIVE_URL_PREFIX) :].strip("/")
        host = rest.split(":", 1)[0].strip()
        return host or "127.0.0.1"
    return "127.0.0.1"


def find_native_bridge(cfg: RuntimeConfig | None = None) -> Path | None:
    """Prefer the configured state build, then bin, then distributed bridges."""
    cands: list[Path] = []
    if cfg is not None:
        cands.extend([
            cfg.state_dir / "mvp_bridge" / "mvp_bridge.exe",
            cfg.bin_dir / "mvp_bridge.exe",
        ])
    cands.extend([
        HARNESS_ROOT / "dist" / "mvp_bridge" / "mvp_bridge.exe",
        ASSET_ROOT / "dist" / "mvp_bridge" / "mvp_bridge.exe",
    ])
    for p in cands:
        if p.is_file():
            return p.resolve()
    return None


def _pe_layout(data: bytes) -> tuple[int, list[tuple[int, int, int, int]], int] | None:
    """Return optional-header offset, section table and data-directory offset."""
    if len(data) < 64 or data[:2] != b"MZ":
        return None
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if pe + 24 > len(data) or data[pe:pe + 4] != b"PE\0\0":
        return None
    count, opt_size = struct.unpack_from("<H", data, pe + 6)[0], struct.unpack_from("<H", data, pe + 20)[0]
    opt = pe + 24
    magic = struct.unpack_from("<H", data, opt)[0]
    if magic not in (0x10B, 0x20B) or opt_size < (112 if magic == 0x20B else 96):
        return None
    dirs = opt + (112 if magic == 0x20B else 96)
    sections = []
    table = opt + opt_size
    for i in range(count):
        off = table + i * 40
        if off + 40 > len(data):
            return None
        vsize, va, raw_size, raw_ptr = struct.unpack_from("<IIII", data, off + 8)
        sections.append((va, max(vsize, raw_size), raw_ptr, raw_size))
    return opt, sections, dirs


def _rva_offset(rva: int, sections: list[tuple[int, int, int, int]]) -> int | None:
    for va, size, ptr, raw_size in sections:
        if va <= rva < va + max(size, 1) and rva - va < raw_size:
            return ptr + rva - va
    return None


@functools.lru_cache(maxsize=16)
def _pe_imports(path: str, mtime_ns: int, size: int, dll_name: str) -> tuple[str, ...] | None:
    try:
        data = Path(path).read_bytes()
        layout = _pe_layout(data)
        if layout is None:
            return None
        _, sections, dirs = layout
        rva, dir_size = struct.unpack_from("<II", data, dirs + 8)
        if not rva or not dir_size:
            return None
        first = _rva_offset(rva, sections)
        if first is None:
            return None
        target = dll_name.casefold()
        found: list[str] = []
        for idx in range(4096):
            off = first + idx * 20
            if off + 20 > len(data):
                return None
            ilt, timedate, forward, name_rva, iat = struct.unpack_from("<IIIII", data, off)
            if not any((ilt, timedate, forward, name_rva, iat)):
                break
            noff = _rva_offset(name_rva, sections)
            if noff is None:
                continue
            end = data.find(b"\0", noff, min(len(data), noff + 512))
            if end < 0:
                continue
            if data[noff:end].decode("ascii", "replace").casefold() != target:
                continue
            thunk_rva = ilt or iat
            toff = _rva_offset(thunk_rva, sections)
            if toff is None:
                return None
            machine = struct.unpack_from("<H", data, struct.unpack_from("<I", data, 0x3C)[0] + 4)[0]
            width = 8 if machine == 0x8664 else 4
            fmt = "<Q" if width == 8 else "<I"
            for n in range(65536):
                pos = toff + n * width
                if pos + width > len(data):
                    return None
                value = struct.unpack_from(fmt, data, pos)[0]
                if not value:
                    break
                if value & (1 << (width * 8 - 1)):
                    continue
                name_off = _rva_offset(value & ((1 << (width * 8 - 1)) - 1), sections)
                if name_off is None or name_off + 2 >= len(data):
                    continue
                end = data.find(b"\0", name_off + 2, min(len(data), name_off + 1024))
                if end >= 0:
                    found.append(data[name_off + 2:end].decode("ascii", "replace"))
        return tuple(found)
    except (OSError, struct.error, IndexError):
        return None


@functools.lru_cache(maxsize=16)
def _pe_exports(path: str, mtime_ns: int, size: int) -> frozenset[str] | None:
    try:
        data = Path(path).read_bytes()
        layout = _pe_layout(data)
        if layout is None:
            return None
        _, sections, dirs = layout
        rva, dir_size = struct.unpack_from("<II", data, dirs)
        if not rva or not dir_size:
            return frozenset()
        off = _rva_offset(rva, sections)
        if off is None or off + 40 > len(data):
            return None
        count, names_rva = struct.unpack_from("<I", data, off + 24)[0], struct.unpack_from("<I", data, off + 32)[0]
        names_off = _rva_offset(names_rva, sections)
        if names_off is None:
            return None
        result = set()
        for i in range(min(count, 65536)):
            pos = names_off + i * 4
            if pos + 4 > len(data):
                break
            name_rva = struct.unpack_from("<I", data, pos)[0]
            name_off = _rva_offset(name_rva, sections)
            if name_off is None:
                continue
            end = data.find(b"\0", name_off, min(len(data), name_off + 4096))
            if end >= 0:
                result.add(data[name_off:end].decode("ascii", "replace"))
        return frozenset(result)
    except (OSError, struct.error, IndexError):
        return None


def effective_runtime_dll(cfg: RuntimeConfig | None, bridge: Path | None = None) -> Path | None:
    candidates = []
    if bridge is not None:
        candidates.append(bridge.parent / "MVP_BaseLib.dll")
    if cfg is not None:
        candidates.extend([
            cfg.bin_dir / "MVP_BaseLib.dll",
            cfg.com_dll_dir / "MVP_BaseLib.dll",
            cfg.bin_dir / "Com_depend" / "MVP_BaseLib.dll",
        ])
    return next((p.resolve() for p in candidates if p.is_file()), None)


def native_bridge_compatibility(cfg: RuntimeConfig | None, bridge: Path | None = None) -> dict[str, Any]:
    """Check bridge imports against the DLL Windows would load, without starting it.

    Returns compatible=None when the PE files cannot be inspected; only a
    confirmed missing export disables the bridge.
    """
    bridge = bridge or find_native_bridge(cfg)
    if bridge is None or not bridge.is_file():
        return {"compatible": None, "reason": "bridge_missing", "bridge": str(bridge or "")}
    dll = effective_runtime_dll(cfg, bridge)
    if dll is None:
        return {"compatible": None, "reason": "runtime_dll_missing", "bridge": str(bridge)}
    imports = _pe_imports(str(bridge), bridge.stat().st_mtime_ns, bridge.stat().st_size, "MVP_BaseLib.dll")
    exports = _pe_exports(str(dll), dll.stat().st_mtime_ns, dll.stat().st_size)
    if imports is None or exports is None:
        return {"compatible": None, "reason": "unreadable_pe", "bridge": str(bridge), "runtime_dll": str(dll)}
    missing = sorted(set(imports) - set(exports))
    return {
        "compatible": not missing,
        "reason": "compatible" if not missing else "missing_exports",
        "bridge": str(bridge),
        "runtime_dll": str(dll),
        "missing_imports": missing,
    }


def native_tcp_alive(host: str = "127.0.0.1", port: int = NATIVE_TCP_PORT, timeout: float = 0.35) -> bool:
    """Check TCP reachability only; this is not evidence of kernel readiness."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _ensure_junction(link_path: Path, target: Path) -> None:
    if not target.is_dir():
        return
    if link_path.exists():
        try:
            if link_path.resolve() == target.resolve():
                return
        except OSError:
            pass
        if link_path.is_symlink() or link_path.is_dir():
            try:
                # Remove directory junction safely without deleting target contents!
                subprocess.run(
                    ["cmd.exe", "/c", "rmdir", str(link_path)],
                    capture_output=True,
                    check=False,
                )
            except OSError:
                pass
    link_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(link_path), str(target)],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 and not link_path.exists():
        raise RuntimeFailure(f"无法创建原生沙盒目录映射 {link_path} -> {target}")


def _ensure_local_sandbox(cfg: RuntimeConfig, bridge_src: Path, *, project_xml_dir: Path | None = None) -> Path:
    """Prepare isolated <state_dir>/native_runtime/ with Com_dll & Com_depend junctions."""
    rt_root = (cfg.state_dir / "native_runtime").resolve()
    rt_root.mkdir(parents=True, exist_ok=True)

    dst_exe = rt_root / "mvp_bridge.exe"
    src_stat = bridge_src.stat()
    need_copy = not dst_exe.is_file()
    if not need_copy:
        dst_stat = dst_exe.stat()
        need_copy = (dst_stat.st_size != src_stat.st_size) or (dst_stat.st_mtime_ns != src_stat.st_mtime_ns)
    if need_copy:
        shutil.copy2(bridge_src, dst_exe)

    _ensure_junction(rt_root / "Com_dll", cfg.com_dll_dir)
    if (cfg.bin_dir / "Com_depend").is_dir():
        _ensure_junction(rt_root / "Com_depend", cfg.bin_dir / "Com_depend")

    proj_link = rt_root / "Project"
    if project_xml_dir is not None and project_xml_dir.is_dir():
        _ensure_junction(proj_link, project_xml_dir)
    else:
        if proj_link.exists() and proj_link.is_symlink():
            subprocess.run(["cmd.exe", "/c", "rmdir", str(proj_link)], capture_output=True, check=False)
        proj_link.mkdir(parents=True, exist_ok=True)
    return dst_exe


def dll_search_paths(cfg: RuntimeConfig | None) -> list[str]:
    return [str(p) for p in (cfg.bin_dir, cfg.bin_dir / "Com_depend", cfg.com_dll_dir) if p.is_dir()] if cfg else []


def _bridge_env(cfg: RuntimeConfig | None) -> dict[str, str]:
    env = os.environ.copy()
    extra = dll_search_paths(cfg)
    if extra:
        env["PATH"] = ";".join(extra) + ";" + env.get("PATH", "")
    return env


def native_health(
    cfg: RuntimeConfig | None = None,
    *,
    host: str = "127.0.0.1",
    probe: bool = False,
    timeout: float = 3.0,
    route: RuntimeRoute | None = None,
) -> dict[str, Any]:
    """Read-only health; opt-in probe connects to a host, never starts a kernel.

    Old bridges report license_ok=true in connect mode without checking a license.
    Keep that claim in probe evidence but do not promote it to verified health.
    """
    requested = _check_native_route(route)
    cfg = cfg or RuntimeConfig.load()
    bridge = find_native_bridge(cfg)
    result: dict[str, Any] = {
        "transport": "native_18066", "source": "native_probe" if probe else "static",
        "fallback": False, "bridge_path": str(bridge) if bridge else None,
        "bridge_exists": bridge is not None,
        "tcp_open": native_tcp_alive(host, timeout=min(timeout, 0.35)),
        "probed": False, "mvp_initial": None, "license_ok": None,
        "tree_ok": None, "kernel_ready": False, "native_online": False,
        "capabilities": {name: None for name in ("tree", "attrs", "get", "set", "snap")},
        "dll_search_paths": dll_search_paths(cfg), "error": None,
    }
    result["capabilities"].update({name: False for name in (
        "slots", "command", "capture_bundle", "events", "script_write", "project_save",
    )})
    if not probe:
        return result
    if bridge is None or not result["tcp_open"]:
        result["error"] = {"code": "BRIDGE_NOT_FOUND" if bridge is None else "NATIVE_TCP_UNAVAILABLE"}
        return result
    result["probed"] = True
    try:
        data = run_bridge(cfg, ["probe"], host=host, timeout=timeout, route=requested)
    except RuntimeFailure as exc:
        result["error"] = {"message": str(exc), **exc.details}
        return result
    result["probe"] = data
    for key in ("protocol_version", "bridge_version", "build_arch", "runtime_version", "runtime_dll_path"):
        if key in data:
            result[key] = data[key]
    if result.get("runtime_dll_path"):
        result["runtime_dll_matches"] = (
            Path(result["runtime_dll_path"]).resolve() == (cfg.bin_dir / "MVP_BaseLib.dll").resolve()
        )
    result["mvp_initial"] = data.get("mvp_initial", True) is True
    if data.get("license_checked") is True:
        result["license_ok"] = data.get("license_ok")
    tree = data.get("tree")
    # Legacy empty trees cannot distinguish an empty kernel from a NULL tree.
    valid_tree = isinstance(tree, dict) and isinstance(tree.get("components"), list)
    result["tree_ok"] = bool(valid_tree and (
        tree["components"] or tree.get("factories") or data.get("tree_ok") is True
    ) and data.get("tree_ok") is not False)
    result["components_count"] = len(tree["components"]) if valid_tree else None
    caps = data.get("capabilities")
    if isinstance(caps, dict):
        result["capabilities"].update({k: v for k, v in caps.items() if isinstance(v, bool)})
    result["capabilities"]["tree"] = result["tree_ok"]
    result["native_online"] = result["mvp_initial"] and result["tree_ok"]
    result["kernel_ready"] = result["native_online"] and result["license_ok"] is True
    result["source"] = "native_live"
    return result


def run_bridge(
    cfg: RuntimeConfig | None,
    args: Sequence[str],
    *,
    local: bool = False,
    host: str = "127.0.0.1",
    project_xml_dir: Path | None = None,
    timeout: float = 20.0,
    route: RuntimeRoute | None = None,
) -> dict[str, Any]:
    """Execute mvp_bridge.exe in either TCP 18066 client mode or isolated headless local mode."""
    _check_native_route(route)
    if local and cfg is None:
        raise UsageError("本地无头内核模式需要提供 RuntimeConfig")
    cfg = cfg or RuntimeConfig.load()
    bridge_src = find_native_bridge(cfg)
    if bridge_src is None:
        raise RuntimeFailure(
            "未找到 mvp_bridge.exe（请先执行 tools\\build_native_bridge.ps1 构建原生桥接器）",
            details={"code": "BRIDGE_NOT_FOUND", "transport": "native", "fallback": False},
        )

    compatibility = native_bridge_compatibility(cfg, bridge_src)
    if compatibility.get("compatible") is False:
        raise RuntimeFailure(
            "原生桥接器与当前 MVP 内核版本不兼容",
            details={**compatibility, "code": "BRIDGE_START_FAILED", "reason": "bridge_incompatible",
                     "transport": "native"},
        )
    if local:
        if cfg is None:
            raise UsageError("本地无头内核模式需要提供 RuntimeConfig")
        exe_to_run = _ensure_local_sandbox(cfg, bridge_src, project_xml_dir=project_xml_dir)
        cmd = [str(exe_to_run), args[0], "--local", *args[1:]]
        cwd = str(exe_to_run.parent)
    else:
        exe_to_run = bridge_src
        cmd = [str(exe_to_run), args[0], "--connect", host, *args[1:]]
        cwd = str(cfg.bin_dir if cfg and cfg.bin_dir.is_dir() else bridge_src.parent)

    env = _bridge_env(cfg)
    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=timeout,
            check=False,
            **popen_kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        details = {"code": "BRIDGE_TIMEOUT", "operation": args[0], "transport": "native"}
        for line in (exc.stderr or b"").splitlines():
            if line.startswith(b"VCLI_STAGE:"):
                details["bridge_stage"] = line[11:][:48].decode("ascii", "replace")
        raise RuntimeFailure(
            f"mvp_bridge 执行超时 ({timeout}s): {args[0]}", phase="timeout",
            details=details,
            partial=args[0] == "set",
        ) from exc
    except OSError as exc:
        raise RuntimeFailure(
            f"无法启动 mvp_bridge: {exc}",
            details={"code": "BRIDGE_START_FAILED", "operation": args[0], "transport": "native"},
        ) from exc

    raw_lines = [ln for ln in (proc.stdout or b"").splitlines() if ln.strip()]
    parsed: dict[str, Any] | None = None
    for raw_ln in reversed(raw_lines):
        for enc in ("utf-8", "gbk"):
            try:
                obj = json.loads(raw_ln.decode(enc))
                if isinstance(obj, dict) and "ok" in obj:
                    parsed = obj
                    break
            except (UnicodeDecodeError, ValueError):
                continue
        if parsed is not None:
            break

    if parsed is None:
        out_txt = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        err_txt = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeFailure(
            f"mvp_bridge 未返回合法 JSON (rc={proc.returncode}): {err_txt or out_txt[:300]}",
            details={"code": "BRIDGE_CRASHED" if proc.returncode else "BRIDGE_INVALID_JSON",
                     "operation": args[0], "returncode": proc.returncode,
                     "stdout": out_txt, "stderr": err_txt, "transport": "native"},
            partial=args[0] == "set",
        )

    if parsed.get("ok") is not True or proc.returncode != 0:
        error = parsed.get("error")
        code = error.get("code") if isinstance(error, dict) else parsed.get("code")
        if not code:
            code = parsed.get("error_code")
        raise RuntimeFailure(
            str(error or f"mvp_bridge 调用失败: {args[0]}"),
            details={"code": code or "BRIDGE_OPERATION_FAILED", "operation": args[0],
                     "returncode": proc.returncode, "response": parsed,
                     "data": parsed.get("data"), "transport": "native", "fallback": False},
            partial=args[0] == "set",
        )
    data = parsed.get("data")
    if not isinstance(data, dict):
        raise RuntimeFailure("mvp_bridge data 必须为 JSON 对象", details={"response": parsed})
    return dict(data)


def get_components(cfg: RuntimeConfig | None, *, host: str = "127.0.0.1") -> list[str]:
    data = run_bridge(cfg, ["tree"], local=False, host=host)
    return [str(x) for x in (data.get("components") or [])]


def get_component_info(cfg: RuntimeConfig | None, comp: str, *, host: str = "127.0.0.1",
                       metadata_only: bool = False) -> dict[str, Any]:
    data = run_bridge(cfg, ["catalog" if metadata_only else "attrs", comp], local=False, host=host)
    attrs = []
    for row in data.get("attributes") or []:
        attrs.append({
            "name": str(row.get("name") or ""),
            "value": str(row.get("value") if row.get("value") is not None else ""),
            "type": row.get("type_id") if row.get("type_id") is not None else str(row.get("type") or ""),
            "type_name": str(row.get("type") or ""),
            "range": str(row.get("link") or ""),
            "output": bool(row.get("output")),
            "readonly": bool(row.get("readonly")),
            "has_link": bool(row.get("has_link")),
        })
    return {
        "component": str(data.get("component") or comp),
        "describe": str(data.get("describe") or ""),
        "attributes": attrs,
    }


def get_attr_values(
    cfg: RuntimeConfig | None,
    keys: Sequence[str],
    *,
    host: str = "127.0.0.1",
    partial: bool = False,
) -> dict[str, Any]:
    data = run_bridge(cfg, ["get", *keys], local=False, host=host)
    raw_values = data.get("values")
    raw_missing = data.get("missing", [])
    if (not isinstance(raw_values, dict) or not isinstance(raw_missing, list)
            or any(not isinstance(k, str) or k not in keys for k in [*raw_values, *raw_missing])
            or len(set(raw_missing)) != len(raw_missing)
            or set(raw_values) & set(raw_missing)
            or set(raw_values) | set(raw_missing) != set(keys)):
        raise RuntimeFailure("原生 get 返回非法或不完整属性集合", details={"data": data, "transport": "native"})
    values = {k: None if v is None else str(v) for k, v in raw_values.items()}
    missing = list(raw_missing)
    for key, value in values.items():
        if value is None:
            missing.append(key)
    errors = dict(data.get("errors") or {})
    errors.update({key: errors.get(key, "原生内核未返回该属性") for key in missing})
    result = {"values": values, "missing": missing, "errors": errors,
              "transport": "native", "source": "native_live", "fallback": False, "probe_count": 1}
    if missing and not partial:
        raise RuntimeFailure(f"原生属性不存在: {', '.join(missing)}", details=result)
    return result


def set_attributes(
    cfg: RuntimeConfig | None,
    updates: Mapping[str, Any],
    *,
    host: str = "127.0.0.1",
) -> dict[str, Any]:
    pairs = [f"{k}={v}" for k, v in updates.items()]
    data = run_bridge(cfg, ["set", *pairs], local=False, host=host)
    return {
        "updated": dict(data.get("updated") or {}),
        "failed": list(data.get("failed") or []),
    }


def save_project(
    cfg: RuntimeConfig | None,
    target: str | Path,
    *,
    host: str = "127.0.0.1",
    local: bool = False,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Ask the kernel to save the current project and verify the file on disk.

    The bridge only reports success after the file exists and is non-empty; the
    caller must still validate XML content and read back critical attributes.
    """
    if not local and cfg is None:
        cfg = RuntimeConfig.load()
    data = run_bridge(cfg, ["project-save", str(target)], local=local, host=host, timeout=timeout)
    raw_path = Path(str(data.get("path") or target))
    if not raw_path.is_absolute() and cfg is not None:
        root = cfg.state_dir / "native_runtime" if local else cfg.bin_dir
        raw_path = root / raw_path
    path = raw_path.resolve()
    if not path.is_file() or path.stat().st_size <= 0:
        raise RuntimeFailure(
            f"原生保存未生成有效工程文件: {path}",
            details={"code": "MVP_SAVE_FAILED", "path": str(path), "data": data},
        )
    return {**data, "path": str(path), "verified": True, "transport": "native"}


def listen_events(
    cfg: RuntimeConfig,
    *,
    duration_ms: int = 1000,
    max_events: int = 128,
    local: bool = False,
    host: str = "127.0.0.1",
    timeout: float | None = None,
) -> dict[str, Any]:
    """Register the SDK event callback for a bounded window and return events.

    EVENTS carry no frame/inspection identity in ``EVENT_INFO``; the bridge marks
    every row ``sync_status=event_received`` and never claims exact sync.
    """
    if duration_ms < 0 or max_events <= 0:
        raise UsageError("duration_ms 必须 >= 0 且 max_events > 0")
    timeout = timeout if timeout is not None else duration_ms / 1000.0 + 15.0
    data = run_bridge(
        cfg,
        ["listen-events", "--duration-ms", str(int(duration_ms)), "--max-events", str(int(max_events))],
        local=local,
        host=host,
        timeout=timeout,
    )
    events = data.get("events") if isinstance(data.get("events"), list) else []
    return {
        "events": events,
        "dropped": int(data.get("dropped") or 0),
        "duration_ms": int(data.get("duration_ms") or duration_ms),
        "transport": "local_sandbox" if local else "native_live",
        "sync_status": "event_received",
    }


def script_read(
    cfg: RuntimeConfig,
    root: str | Path,
    name: str,
    *,
    host: str = "127.0.0.1",
    local: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    return run_bridge(cfg, ["script-read", str(root), name], local=local, host=host, timeout=timeout)


def script_write(
    cfg: RuntimeConfig,
    root: str | Path,
    name: str,
    *,
    content: str | None = None,
    content_file: str | Path | None = None,
    host: str = "127.0.0.1",
    local: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    if (content is None) == (content_file is None):
        raise UsageError("script_write 需要且只能提供 content 或 content_file 之一")
    argv: list[str] = ["script-write", str(root), name]
    if content_file is not None:
        argv.extend(["--content-file", str(content_file)])
    else:
        argv.extend(["--content", str(content)])
    data = run_bridge(cfg, argv, local=local, host=host, timeout=timeout)
    if not data.get("verified"):
        raise RuntimeFailure("原生脚本写入未通过读回校验", details={"data": data})
    return data


def script_delete(
    cfg: RuntimeConfig,
    root: str | Path,
    name: str,
    *,
    host: str = "127.0.0.1",
    local: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    return run_bridge(cfg, ["script-delete", str(root), name], local=local, host=host, timeout=timeout)


def reload_script(
    cfg: RuntimeConfig,
    component: str,
    filename: str,
    *,
    host: str = "127.0.0.1",
    local: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Re-set 组件源代码文件 (the vendor UI's reload/compile trigger) and read back."""
    update = {f"{component}.组件源代码文件": filename}
    data = run_bridge(
        cfg, ["set", *[f"{k}={v}" for k, v in update.items()]], local=local, host=host, timeout=timeout
    )
    if data.get("failed"):
        raise RuntimeFailure(
            "脚本重载触发失败", details={"code": "MVP_SET_ATTRIBUTE_FAILED", "failed": data.get("failed")}
        )
    readback = run_bridge(cfg, ["get", f"{component}.组件源代码文件"], local=local, host=host, timeout=timeout)
    got = (readback.get("values") or {}).get(f"{component}.组件源代码文件")
    if got != filename:
        raise RuntimeFailure(
            "脚本重载后属性读回不一致",
            details={"code": "MVP_RELOAD_READBACK_MISMATCH", "requested": filename, "readback": got},
        )
    return {
        "component": component,
        "filename": filename,
        "reload_requested": True,
        "readback": got,
        "frames_verified": False,
        "note": "reload trigger acknowledged; frame-level effect requires a follow-up snap/sample",
    }


def component_command(
    cfg: RuntimeConfig,
    component: str,
    command_id: int,
    *,
    input_text: str | None = None,
    input_file: str | Path | None = None,
    host: str = "127.0.0.1",
    local: bool = False,
    timeout: float = 30.0,
    max_output: int = 64 * 1024 * 1024,
) -> dict[str, Any]:
    """Call MVP_ComponentCommand and decode the size-limited binary output."""
    import base64
    import binascii

    argv: list[str] = ["component-command", "--component", component, "--command-id", str(int(command_id))]
    if input_file is not None:
        argv.extend(["--input-file", str(input_file)])
    elif input_text is not None:
        argv.extend(["--input-text", input_text])
    data = run_bridge(cfg, argv, local=local, host=host, timeout=timeout)
    size = int(data.get("output_size") or 0)
    if size > max_output:
        raise RuntimeFailure(f"component command 输出过大: {size} bytes")
    try:
        raw = base64.b64decode(str(data.get("output_base64") or ""), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RuntimeFailure(f"component command 返回非法 base64: {exc}") from exc
    if len(raw) != size:
        raise RuntimeFailure(f"component command 输出长度不一致: {len(raw)} != {size}")
    return {**data, "output": raw}


def _gbk_decode(raw: bytes) -> str:
    try:
        return raw.decode("gbk")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _image_report_struct():
    """ctypes mirror of IMAGE_REPORT_DATA (48 bytes on the vendor x64 build)."""
    import ctypes

    class _DrawMethod(ctypes.Structure):
        _fields_ = [
            ("SrcGray", ctypes.c_ubyte),
            ("ReplaceRed", ctypes.c_ubyte),
            ("ReplaceGreen", ctypes.c_ubyte),
            ("ReplaceBlue", ctypes.c_ubyte),
            ("DrawMode", ctypes.c_int),
        ]

    class _ImageReport(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_int),
            ("top", ctypes.c_int),
            ("right", ctypes.c_int),
            ("bottom", ctypes.c_int),
            ("ImageType", ctypes.c_int),
            ("ImageSize", ctypes.c_int),
            ("m_bOK", ctypes.c_bool),
            ("DrawMethod", _DrawMethod),
            ("pImageBuff", ctypes.c_void_p),
        ]

    return _ImageReport


_PIXEL_BPP = {1: 1, 2: 3, 3: 4}  # MONO8 / RGB24 / RGB32


def parse_image_report(raw: bytes) -> dict[str, Any]:
    """Parse the header+pixels buffer returned by ISP_GETCURRENTIMAGE / IPO_GETOUTPUTIMAGE."""
    struct = _image_report_struct()
    header_size = __import__("ctypes").sizeof(struct)
    if len(raw) < header_size:
        raise RuntimeFailure(f"远程图像缓冲不足头部长度: {len(raw)} < {header_size}")
    header = struct.from_buffer_copy(raw[:header_size])
    width = int(header.right) - int(header.left)
    height = int(header.bottom) - int(header.top)
    if width <= 0 and int(header.right) > 0:
        width = int(header.right)
    if height <= 0 and int(header.bottom) > 0:
        height = int(header.bottom)
    if width <= 0 or height <= 0:
        raise RuntimeFailure(f"远程图像尺寸非法: {width}x{height}")
    bpp = _PIXEL_BPP.get(int(header.ImageType))
    if bpp is None:
        raise RuntimeFailure(f"不支持的远程图像类型: {header.ImageType}")
    expected = width * height * bpp
    if int(header.ImageSize) != expected:
        raise RuntimeFailure(
            f"远程图像长度与几何不一致: ImageSize={header.ImageSize}, expected={expected}"
        )
    pixels = raw[header_size : header_size + expected]
    if len(pixels) != expected:
        raise RuntimeFailure(f"远程图像像素截断: {len(pixels)} != {expected}")
    return {
        "width": width,
        "height": height,
        "image_type": int(header.ImageType),
        "bpp": bpp,
        "image_size": expected,
        "ok": bool(header.m_bOK),
        "pixels": pixels,
        "header_size": header_size,
    }


def read_remote_image(
    cfg: RuntimeConfig,
    component: str,
    *,
    kind: str = "output",
    host: str = "127.0.0.1",
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Fetch a remote current/output image via the verified ISP/IPO commands."""
    command_id = 305 if kind == "output" else 304
    result = component_command(cfg, component, command_id, host=host, timeout=timeout)
    parsed = parse_image_report(result["output"])
    return {**parsed, "component": component, "command_id": command_id}


def contour_region(
    cfg: RuntimeConfig,
    component: str,
    *,
    image: str | Path,
    out: str | Path,
    params: str = "1,10,30",
    host: str = "127.0.0.1",
    local: bool = False,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """PRE_PROC_GET_CONTOUR_REGION(401); input must be MONO8, output is a mask image."""
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    data = run_bridge(
        cfg,
        ["contour-region", component, "--image", str(image), "--out", str(out), "--param", params],
        local=local,
        host=host,
        timeout=timeout,
    )
    return {**data, "transport": "local_sandbox" if local else "native_live"}


def probe_schema(
    cfg: RuntimeConfig,
    factory: str,
    *,
    libs: str = "BasePackage;PowerCV;",
    host: str = "127.0.0.1",
    local: bool = True,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Create a temporary factory instance and read its runtime schema/slots.

    The instance is deleted by the bridge before it reports success; a failed
    deletion is an error, never a silent leak.
    """
    data = run_bridge(
        cfg,
        ["schema-probe", "--libs", libs, "--algo", factory],
        local=local,
        host=host,
        timeout=timeout,
    )
    schema = data.get("schema") if isinstance(data.get("schema"), dict) else {}
    return {
        "factory": str(data.get("factory") or factory),
        "instance": data.get("instance"),
        "schema_source": str(data.get("schema_source") or "native_runtime"),
        "verified": True,
        "attributes": list(schema.get("attributes") or []),
        "slots": list(data.get("slots") or []),
        "raw": data,
        "transport": "local_sandbox" if local else "native_live",
    }


def snap_component_image(
    cfg: RuntimeConfig | None,
    comp: str,
    *,
    attrs: Sequence[str] | None = None,
    host: str = "127.0.0.1",
    full_shape: bool = False,
    shape_only: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Capture BMP bytes via native MVP_GetProcImageResult over TCP 18066 and return PNG bytes + meta."""
    from PIL import Image
    import io

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        bmp_path = Path(td) / "native_snap.bmp"
        argv: list[str] = ["snap", comp, "--out", str(bmp_path)]
        for a in attrs or ():
            argv.extend(["--attr", str(a)])
        if full_shape:
            argv.append("--full-shape")
        data = run_bridge(cfg, argv, local=False, host=host)
        if not bmp_path.is_file() and not shape_only:
            raise RuntimeFailure(f"原生抓图未生成图像文件: {bmp_path}")
        img_bytes = b""
        if not shape_only and bmp_path.is_file():
            with Image.open(bmp_path) as im:
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                img_bytes = buf.getvalue()
        return img_bytes, {
            "component": comp,
            "width": data.get("width"),
            "height": data.get("height"),
            "msg": data.get("msg"),
            "attrs": dict(data.get("attrs") or {}),
            "shapes": data.get("shapes"),
            "shape_only": bool(shape_only),
            # A PROC_IMAGE_RESULT snapshot is not an atomic frame: attributes
            # passed via --attr are read separately after the image.
            "atomic": False,
            "sync_status": str(data.get("sync_status") or "component_result"),
        }


def eval_sandbox(
    cfg: RuntimeConfig,
    *,
    algo_type: str,
    image_path: str | Path,
    params: Sequence[str] | None = None,
    links: Sequence[str] | None = None,
    libs: str = "BasePackage;PowerCV;",
    out_img: str | Path | None = None,
    export_xml: str | None = None,
    wait_ms: int = 2500,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Run one built-in algorithm headless inside an isolated MVP_BaseLib sandbox."""
    src_img = Path(image_path).resolve()
    if not src_img.exists():
        raise UsageError(f"输入图像或目录不存在: {src_img}")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        tmp_dir = Path(td)
        if src_img.is_file():
            staged_dir = tmp_dir / "img_input"
            staged_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_img, staged_dir / src_img.name)
            eff_img_dir = staged_dir
        else:
            eff_img_dir = src_img

        bmp_tmp = tmp_dir / "out_sandbox.bmp"
        argv: list[str] = [
            "eval-sandbox",
            "--libs",
            libs,
            "--algo",
            algo_type,
            "--image",
            str(eff_img_dir),
            "--out",
            str(bmp_tmp),
            "--wait-ms",
            str(int(wait_ms)),
        ]
        eff_params = list(params or ())
        has_roi = any(
            ("=" in str(p)) and str(p).split("=", 1)[0].strip().endswith("区域位置")
            for p in eff_params
        )
        if not has_roi:
            probe_img: Path | None = None
            if src_img.is_file():
                probe_img = src_img
            elif src_img.is_dir():
                for ext in (".bmp", ".png", ".jpg", ".jpeg", ".tif", ".tiff"):
                    hits = sorted(src_img.glob(f"*{ext}"))
                    if hits:
                        probe_img = hits[0]
                        break
            if probe_img is not None:
                try:
                    from PIL import Image

                    with Image.open(probe_img) as pim:
                        iw, ih = pim.size
                    if iw > 1 and ih > 1:
                        eff_params.insert(0, f"区域位置=(0,0),({iw - 1},{ih - 1})")
                except Exception:
                    pass

        for p in eff_params:
            argv.extend(["--param", str(p)])
        for lk in links or ():
            argv.extend(["--link", str(lk)])
        if export_xml:
            argv.extend(["--export-xml", export_xml])

        data = run_bridge(cfg, argv, local=True, timeout=timeout)
        if out_img and bmp_tmp.is_file():
            from PIL import Image

            out_p = Path(out_img).resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            if out_p.suffix.lower() == ".bmp":
                shutil.copy2(bmp_tmp, out_p)
            else:
                with Image.open(bmp_tmp) as im:
                    im.save(out_p)
            if isinstance(data.get("image"), dict):
                data["image"]["path"] = str(out_p)
                data["image"]["format"] = out_p.suffix.lstrip(".").lower()
    return data
