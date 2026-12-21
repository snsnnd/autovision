"""Environment diagnostics and WebApi.dll repair command."""

from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import socket
import subprocess
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

from .. import catalog
from .. import native_client as nc
from .. import xml_store as xs
from ..config import DEFAULT_BIN_DIR, RuntimeConfig
from ..envelope import CommandResult
from ..errors import UsageError, ValidationError


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_walk_webapi(root: Path, max_depth: int = 4) -> list[Path]:
    """Safely find WebApi.dll without traversing node_modules/.git or crashing on WinError 1920 reparse points."""
    hits: list[Path] = []
    skip_dirs = {"node_modules", ".git", "__pycache__", ".venv", "dist", "build"}
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > max_depth:
            continue
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False) and entry.name.casefold() == "webapi.dll":
                            hits.append(Path(entry.path).resolve())
                        elif entry.is_dir(follow_symlinks=False) and entry.name not in skip_dirs and depth < max_depth:
                            stack.append((Path(entry.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return sorted(hits)


def _find_webapi_candidates(cfg: RuntimeConfig, explicit_source: str | None = None) -> list[Path]:
    if explicit_source:
        p = Path(explicit_source).resolve()
        return [p]
    candidates: list[Path] = []
    seen: set[str] = set()
    search_roots = [cfg.bin_dir] + ([DEFAULT_BIN_DIR] if DEFAULT_BIN_DIR.resolve() != cfg.bin_dir.resolve() else [])
    for idx, root in enumerate(search_roots):
        if idx > 0 and candidates:
            break
        if not root.is_dir():
            continue
        for sub_name in ("VisionCLI", "WebApi", "项目"):
            sub = root / sub_name
            if sub.is_dir():
                for hit in _safe_walk_webapi(sub, max_depth=4):
                    key = str(hit).casefold()
                    if key not in seen and hit.parent != cfg.com_dll_dir.resolve():
                        seen.add(key)
                        candidates.append(hit)
    return candidates


def _token_integrity_level() -> dict[str, Any] | None:
    """Read the current token integrity SID (S-1-16-*) without elevation."""
    if os.name != "nt":
        return None
    try:
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except OSError:
        return None

    TOKEN_QUERY = 0x0008
    TokenIntegrityLevel = 25

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
        _fields_ = [("Label", _SID_AND_ATTRIBUTES)]

    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)
    ]
    adv.GetTokenInformation.restype = wintypes.BOOL
    adv.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    adv.ConvertSidToStringSidW.restype = wintypes.BOOL
    adv.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)
    ]
    adv.GetSidSubAuthorityCount.restype = ctypes.POINTER(wintypes.BYTE)
    adv.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    adv.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    adv.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]

    token = wintypes.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        return None
    try:
        size = wintypes.DWORD()
        adv.GetTokenInformation(token, TokenIntegrityLevel, None, 0, ctypes.byref(size))
        if not size.value:
            return None
        buffer = (ctypes.c_char * size.value)()
        if not adv.GetTokenInformation(
            token, TokenIntegrityLevel, buffer, size, ctypes.byref(size)
        ):
            return None
        label = ctypes.cast(buffer, ctypes.POINTER(_TOKEN_MANDATORY_LABEL)).contents
        sid = label.Label.Sid
        rid = 0
        count = adv.GetSidSubAuthorityCount(sid)
        if count and count.contents.value:
            index = int(count.contents.value) - 1
            sub = adv.GetSidSubAuthority(sid, index)
            if sub:
                rid = int(sub.contents.value)
        sid_str: str | None = None
        str_ptr = wintypes.LPWSTR()
        if adv.ConvertSidToStringSidW(sid, ctypes.byref(str_ptr)):
            sid_str = str_ptr.value
            if str_ptr:
                k32.LocalFree(ctypes.cast(str_ptr, ctypes.c_void_p))
        names = {
            0x0000: "untrusted",
            0x1000: "low",
            0x2000: "medium",
            0x2100: "medium_plus",
            0x3000: "high",
            0x4000: "system",
            0x5000: "protected",
        }
        return {
            "sid": sid_str,
            "rid": rid,
            "rid_hex": hex(rid),
            "name": names.get(rid, "unknown"),
        }
    except Exception:
        return None
    finally:
        if token:
            k32.CloseHandle(token)


def _port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _openssh_info() -> dict[str, Any]:
    """Detect OpenSSH client/server binaries, service state, and local port 22."""
    windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    openssh_dir = windir / "System32" / "OpenSSH"
    client = shutil.which("ssh") or shutil.which("ssh.exe")
    client_exe = openssh_dir / "ssh.exe"
    server_exe = openssh_dir / "sshd.exe"
    service_state: str | None = None
    try:
        proc = subprocess.run(
            ["sc.exe", "query", "sshd"],
            capture_output=True,
            text=False,
            check=False,
            timeout=5,
        )
        raw = (proc.stdout or b"") + (proc.stderr or b"")
        text = raw.decode("gbk", errors="replace")
        lowered = text.casefold()
        if "running" in lowered:
            service_state = "running"
        elif "stopped" in lowered:
            service_state = "stopped"
        elif "1060" in text or "does not exist" in lowered or "不存在" in text:
            service_state = "not_installed"
        elif proc.returncode == 0:
            service_state = "installed"
    except (OSError, subprocess.SubprocessError):
        service_state = None
    client_present = bool(client) or client_exe.is_file()
    server_present = server_exe.is_file() or service_state not in (None, "not_installed")
    return {
        "client": client_present,
        "client_path": client or (str(client_exe) if client_exe.is_file() else None),
        "server": server_present,
        "server_path": str(server_exe) if server_exe.is_file() else None,
        "service_state": service_state,
        "port_22_listening": _port_open("127.0.0.1", 22),
    }


def _infer_default_project(cfg: RuntimeConfig) -> Path | None:
    """Best-effort default project for read-only diagnostics; ``None`` if ambiguous."""
    # 1) MVPlatform.cfg StartProject (explicit default)
    try:
        if cfg.cfg_path.is_file():
            from .. import win_ui

            raw = str(win_ui.cfg_values(cfg.cfg_path).get("StartProject") or "").strip()
            if raw:
                candidate = cfg.resolve_project_file(raw)
                if candidate.is_file():
                    return candidate
    except Exception:
        pass
    # 2) exactly one project XML in the project dir
    try:
        if cfg.project_dir.is_dir():
            xmls = [p for p in sorted(cfg.project_dir.glob("*.xml")) if p.is_file()]
            if len(xmls) == 1:
                return xmls[0].resolve()
    except OSError:
        pass
    return None


def doctor_session(cfg: RuntimeConfig) -> CommandResult:
    """Read-only diagnosis of session isolation, integrity, desktop, SSH and host."""
    from .. import session_runner, win_ui
    from ..elevate import is_admin, is_process_elevated

    user = session_runner.current_user()
    current_sid = session_runner.current_session_id()
    active_sid = session_runner.active_console_session_id()
    sessions = session_runner.enumerate_sessions()
    logged_users = session_runner.logged_on_users()
    integrity = _token_integrity_level()
    station = session_runner.window_station_info()
    openssh = _openssh_info()

    exe_path = win_ui.target_paths(cfg, "mvp")[0]
    procs = win_ui.running_processes(exe_path)
    host_rows: list[dict[str, Any]] = []
    same_session = False
    for proc in procs:
        sid = session_runner.process_session_id(proc.pid)
        same = sid is not None and current_sid is not None and int(sid) == int(current_sid)
        same_session = same_session or same
        host_rows.append({"pid": proc.pid, "session": sid, "same_session": same})

    warnings: list[str] = []
    if host_rows and not same_session:
        host_sids = sorted({str(row["session"]) for row in host_rows})
        warnings.append(
            f"宿主运行在会话 {','.join(host_sids)}，当前 CLI 在会话 {current_sid}；"
            "窗口消息/桌面抓图不能跨会话，请使用 --backend powershell 或 host exec-session"
        )
    if current_sid == 0:
        warnings.append(
            "当前进程位于 Windows session 0（服务/SSH 会话）；交互窗口在控制台会话 "
            f"{active_sid}，请使用 host open --backend auto|powershell"
        )

    data = {
        "ok": True,
        "user": user,
        "session_id": current_sid,
        "is_session0": current_sid == 0,
        "active_console_session": active_sid,
        "is_admin": bool(is_admin()),
        "is_elevated": is_process_elevated(os.getpid()),
        "integrity": integrity,
        "window_station": station.get("window_station"),
        "desktop": station.get("desktop"),
        "sessions": sessions,
        "logged_on_users": logged_users,
        "openssh": openssh,
        "host": {
            "exe": str(exe_path),
            "running": bool(procs),
            "pids": [p.pid for p in procs],
            "sessions": host_rows,
            "same_session": same_session,
        },
        "warnings": warnings,
    }
    lines = [
        f"会话诊断: user={user} session={current_sid} "
        f"active_console={active_sid} admin={data['is_admin']} "
        f"integrity={(integrity or {}).get('name')}",
        f"  window_station={station.get('window_station')} desktop={station.get('desktop')}",
        f"  logged_on_users={[u.get('name') for u in logged_users]}",
        f"  openssh client={openssh['client']} server={openssh['server']} "
        f"service={openssh['service_state']} port22={openssh['port_22_listening']}",
        f"  host running={data['host']['running']} pids={data['host']['pids']} "
        f"same_session={same_session}",
    ]
    lines.extend(f"  WARN {warning}" for warning in warnings)
    return CommandResult(data=data, text="\n".join(lines))


def doctor(cfg: RuntimeConfig, *, native_probe: bool = False) -> CommandResult:
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, required: bool = True) -> None:
        checks.append({"name": name, "ok": bool(ok), "required": required, "detail": detail})

    add("bin_dir", cfg.bin_dir.is_dir(), str(cfg.bin_dir))
    add("mvplatform_exe", cfg.exe_path.is_file(), str(cfg.exe_path))
    add("mvplatform_cfg", cfg.cfg_path.is_file(), str(cfg.cfg_path), required=False)
    add("project_dir", cfg.project_dir.is_dir(), str(cfg.project_dir))
    add("com_dll_dir", cfg.com_dll_dir.is_dir(), str(cfg.com_dll_dir))
    native_bridge = nc.find_native_bridge(cfg)
    # Lightweight by default: file/port evidence only. Initializing MVP_BaseLib
    # is opt-in (native_health(probe=True)) so `doctor` never mutates a host.
    native_health = nc.native_health(cfg, probe=native_probe)
    native_18066 = bool(native_health.get("tcp_open"))
    if native_probe:
        error = native_health.get("error") or {}
        add("native_protocol", bool(native_health.get("native_online")),
            f"tcp_open={native_18066}, tree_ok={native_health.get('tree_ok')}, "
            f"error={error.get('code') or error.get('message') or 'none'}", required=False)
        if "runtime_dll_matches" in native_health:
            add("native_runtime_dll", native_health["runtime_dll_matches"],
                f"{native_health['runtime_dll_path']} ({native_health.get('runtime_version')})", required=False)
    add(
        "native_bridge",
        native_bridge is not None,
        f"{native_bridge} (18066_online={native_18066})" if native_bridge else "未构建 mvp_bridge.exe（运行 tools\\build_native_bridge.ps1）",
        required=False,
    )
    webapi_ok = catalog.com_dll_exists(cfg.com_dll_dir, "WebApi")
    cands = [] if webapi_ok else _find_webapi_candidates(cfg)
    webapi_detail = (
        str(cfg.com_dll_dir / "WebApi.dll")
        if webapi_ok
        else (
            f"缺失 (兼容回退可选；原生 18066 内核桥接就绪={native_bridge is not None}，也可运行 `doctor --repair-webapi --apply`)"
            if cands
            else f"缺失 (兼容回退可选；原生 18066 内核桥接就绪={native_bridge is not None})"
        )
    )
    add("webapi_dll", webapi_ok, webapi_detail, required=False)
    add("log_dir", cfg.log_dir.is_dir(), str(cfg.log_dir), required=False)
    holders = xs.holder_names()
    add("no_holders", not holders, ", ".join(holders) if holders else "none", required=False)

    # Static camera parameter-file preflight for the inferred default project.
    camera_para: dict[str, Any] | None = None
    inferred_project = _infer_default_project(cfg)
    if inferred_project is not None:
        from . import host as host_dom

        camera_para = host_dom.camera_para_preflight(cfg, inferred_project)
        para_warnings = list(camera_para.get("warnings") or [])
        if para_warnings:
            add(
                "camera_para",
                False,
                f"{inferred_project.name}: " + "; ".join(para_warnings[:3]),
                required=False,
            )
        else:
            checked = int(camera_para.get("checked") or 0)
            add(
                "camera_para",
                True,
                f"{inferred_project.name}: ok" + (f" ({checked} file(s))" if checked else " (无相机参数文件引用)"),
                required=False,
            )

    ok = all(item["ok"] for item in checks if item["required"])
    lines = ["环境自检: " + ("通过" if ok else "失败")]
    for item in checks:
        tag = "OK  " if item["ok"] else ("FAIL" if item["required"] else "WARN")
        lines.append(f"  {tag} {item['name']}: {item['detail']}")
    return CommandResult(
        data={
            "ok": ok,
            "camera_para": camera_para,
            "native_bridge_ready": native_bridge is not None,
            "native_bridge_path": str(native_bridge) if native_bridge else None,
            "native_18066_online": native_18066,
            "native_kernel_ready": native_health.get("kernel_ready") is True,
            "native_health": native_health,
            "native_probe_requested": bool(native_probe),
            "webapi_ready": webapi_ok,
            "webapi_candidates": [str(p) for p in cands],
            "checks": checks,
            "state_dir": str(cfg.state_dir),
        },
        text="\n".join(lines),
        returncode=0 if ok else 4,
        phase="validation" if not ok else "ok",
    )


def doctor_repair_webapi(
    cfg: RuntimeConfig,
    *,
    source: str | None = None,
    apply: bool = False,
) -> CommandResult:
    """Discover, validate PE signature, and install missing Com_dll/WebApi.dll safely."""
    dst_dir = cfg.com_dll_dir.resolve()
    dst_dll = dst_dir / "WebApi.dll"
    already_present = dst_dll.is_file()
    candidates = _find_webapi_candidates(cfg, explicit_source=source)
    if not candidates:
        raise ValidationError(
            "未找到可用的 WebApi.dll 源文件（请通过 --source <path/to/WebApi.dll> 显式指定）"
        )
    src = candidates[0]
    if not src.is_file():
        raise UsageError(f"指定的 WebApi.dll 不存在: {src}")
    raw = src.read_bytes()
    if len(raw) < 1024 or raw[:2] != b"MZ":
        raise ValidationError(f"源文件不是有效的 Windows PE DLL: {src}")

    src_sha256 = _sha256_file(src)
    dst_sha256 = _sha256_file(dst_dll) if already_present else None
    same_binary = bool(dst_sha256 and dst_sha256 == src_sha256)
    backup_path: str | None = None

    data: dict[str, Any] = {
        "source": str(src),
        "target": str(dst_dll),
        "size": len(raw),
        "sha256": src_sha256,
        "already_present": already_present,
        "same_binary": same_binary,
        "candidates": [str(c) for c in candidates],
        "applied": False,
        "effect_tier": "previewed",
    }

    if not apply:
        return CommandResult(
            data=data,
            text=(
                f"预览补充 WebApi.dll: {src} ({len(raw)} bytes, sha256={src_sha256[:12]}) -> {dst_dll}"
                + (" [目标已存在相同文件]" if same_binary else "")
            ),
        )

    xs.assert_no_holders()
    dst_dir.mkdir(parents=True, exist_ok=True)
    if already_present and not same_binary:
        bdir = (cfg.backup_dir / "dll_backups").resolve()
        bdir.mkdir(parents=True, exist_ok=True)
        bdest = bdir / f"WebApi_{time.strftime('%Y%m%d_%H%M%S')}.dll"
        shutil.copy2(dst_dll, bdest)
        backup_path = str(bdest)

    if not same_binary:
        shutil.copy2(src, dst_dll)
        pdb_src = src.with_suffix(".pdb")
        if pdb_src.is_file() and not dst_dll.with_suffix(".pdb").is_file():
            shutil.copy2(pdb_src, dst_dll.with_suffix(".pdb"))

    data.update({
        "applied": True,
        "effect_tier": "applied_to_disk",
        "backup_path": backup_path,
        "target_exists": dst_dll.is_file(),
    })
    return CommandResult(
        data=data,
        text=f"已部署 WebApi.dll -> {dst_dll} (sha256={src_sha256[:12]})",
    )
