"""Run a command inside the interactive Windows session via a temporary task.

SSH sessions often land in Windows session 0 (services) while the MVP GUI runs
in session 1.  Window messages and desktop capture cannot cross that boundary.
This module creates a short-lived scheduled task in the *interactive* session
(``/IT /RL HIGHEST``), runs a temporary ``.cmd`` wrapper, captures stdout /
stderr / exit code from files, and must always delete the task afterwards.

Design rules:

* Building command lines is separated into pure helpers so tests never create a
  real task or require UAC / a desktop.
* The scheduled task is always deleted in ``finally``; partial task metadata is
  returned with the failure when possible.
* No credentials are stored and no group membership is changed.  Elevation is
  only the task's ``/RL HIGHEST`` run level (or the existing UAC helpers).
"""

from __future__ import annotations

import ctypes
import getpass
import os
import subprocess
import tempfile
import time
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any, Iterable, Sequence

from .errors import RuntimeFailure, UsageError

SESSION_INTERACTIVE = "interactive"
DEFAULT_TASK_PREFIX = "VisionCliSession"

_ACTIVE_STATES = {0, 1, 5}  # WTSActive / WTSConnected / WTSIdle
_WTS_STATE_NAMES = {
    0: "active",
    1: "connected",
    2: "connect_query",
    3: "shadow",
    4: "disconnected",
    5: "idle",
    6: "listen",
    7: "reset",
    8: "down",
    9: "init",
}


class _WTS_SESSION_INFO(ctypes.Structure):
    _fields_ = [
        ("SessionId", wintypes.DWORD),
        ("pWinStationName", wintypes.LPWSTR),
        ("State", ctypes.c_int),
    ]


def _require_nt(action: str) -> None:
    if os.name != "nt":
        raise RuntimeFailure(f"{action} 仅支持 Windows 会话")


def _decode_output(raw: bytes | None) -> str:
    if not raw:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def current_user() -> str:
    """Best-effort current Windows account name (never a credential)."""
    name = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if name:
        return str(name)
    try:
        return getpass.getuser()
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Session / logon enumeration (ctypes, read-only)
# ---------------------------------------------------------------------------


def _wts_api() -> Any | None:
    if os.name != "nt":
        return None
    try:
        wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
    except OSError:
        return None
    wts.WTSEnumerateSessionsW.restype = wintypes.BOOL
    wts.WTSEnumerateSessionsW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_WTS_SESSION_INFO)),
        ctypes.POINTER(wintypes.DWORD),
    ]
    wts.WTSQuerySessionInformationW.restype = wintypes.BOOL
    wts.WTSQuerySessionInformationW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.POINTER(ctypes.POINTER(ctypes.c_wchar)),
        ctypes.POINTER(wintypes.DWORD),
    ]
    wts.WTSFreeMemory.restype = None
    wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
    return wts


def _wts_username(wts: Any, session_id: int) -> str:
    WTS_USER_NAME = 5
    buf = ctypes.POINTER(ctypes.c_wchar)()
    length = wintypes.DWORD()
    try:
        if wts.WTSQuerySessionInformationW(
            None, int(session_id), WTS_USER_NAME, ctypes.byref(buf), ctypes.byref(length)
        ):
            try:
                return ctypes.wstring_at(buf) if buf else ""
            finally:
                if buf:
                    wts.WTSFreeMemory(ctypes.cast(buf, ctypes.c_void_p))
    except Exception:
        pass
    return ""


def enumerate_sessions() -> list[dict[str, Any]]:
    """Return WTS sessions with id / state / winstation / username (read-only)."""
    wts = _wts_api()
    if wts is None:
        return []
    pointer = ctypes.POINTER(_WTS_SESSION_INFO)()
    count = wintypes.DWORD()
    if not wts.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(pointer), ctypes.byref(count)):
        return []
    rows: list[dict[str, Any]] = []
    try:
        array = ctypes.cast(pointer, ctypes.POINTER(_WTS_SESSION_INFO))
        for index in range(int(count.value)):
            info = array[index]
            state = int(info.State)
            rows.append({
                "session_id": int(info.SessionId),
                "winstation": info.pWinStationName or "",
                "state": state,
                "state_name": _WTS_STATE_NAMES.get(state, str(state)),
                "username": _wts_username(wts, int(info.SessionId)),
            })
    finally:
        try:
            wts.WTSFreeMemory(ctypes.cast(pointer, ctypes.c_void_p))
        except Exception:
            pass
    return rows


def logged_on_users() -> list[dict[str, Any]]:
    """Merge ``psutil.users()`` and WTS sessions into a deduplicated user list."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        import psutil

        for user in psutil.users():
            name = str(getattr(user, "name", "") or "")
            key = name.casefold()
            if not key or key in seen:
                continue
            seen.add(key)
            rows.append({
                "name": name,
                "terminal": getattr(user, "terminal", None),
                "host": getattr(user, "host", None),
            })
    except Exception:
        pass
    for session in enumerate_sessions():
        name = str(session.get("username") or "")
        key = name.casefold()
        if not key or key in seen:
            continue
        if int(session.get("state", -1)) in _ACTIVE_STATES:
            seen.add(key)
            rows.append({
                "name": name,
                "session_id": session.get("session_id"),
                "winstation": session.get("winstation"),
                "state": session.get("state_name"),
            })
    return rows


def is_user_logged_on(name: str | None) -> bool | None:
    """Return True/False when logon state is known, otherwise ``None``.

    ``None`` means enumeration was unavailable; callers may proceed but should
    surface that uncertainty.  ``False`` means we positively know the user has
    no interactive logon, so a ``/IT`` task would silently never run.
    """
    target = str(name or "").strip().casefold()
    if not target:
        return None
    users = logged_on_users()
    if users:
        return any(str(u.get("name") or "").casefold() == target for u in users)
    if os.name != "nt":
        return None
    try:
        proc = subprocess.run(
            ["query", "user"],
            capture_output=True,
            text=False,
            check=False,
            timeout=8,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = _decode_output(proc.stdout).casefold()
    if target in text:
        return True
    if proc.returncode == 0:
        return False
    return None


def current_session_id() -> int | None:
    """Windows session id of the current process."""
    if os.name != "nt":
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.ProcessIdToSessionId.restype = wintypes.BOOL
        k32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        sid = wintypes.DWORD()
        if k32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return None


def process_session_id(pid: int) -> int | None:
    """Windows session id for ``pid`` (read-only)."""
    if os.name != "nt":
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.ProcessIdToSessionId.restype = wintypes.BOOL
        k32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        sid = wintypes.DWORD()
        if k32.ProcessIdToSessionId(int(pid), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return None


def active_console_session_id() -> int | None:
    """Active physical-console session id, or ``None`` when there is none."""
    if os.name != "nt":
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
        sid = int(k32.WTSGetActiveConsoleSessionId())
        return None if sid in (-1, 0xFFFFFFFF) else sid
    except Exception:
        return None


def resolve_session(session: Any) -> int | None:
    """Resolve ``"interactive"``/``None`` to the active console session id.

    Accepts an explicit integer session id unchanged (including 0).
    """
    if session is None:
        return active_console_session_id()
    text = str(session).strip()
    if not text or text.casefold() in {"interactive", "console", "active", "auto"}:
        return active_console_session_id()
    try:
        return int(text)
    except (TypeError, ValueError) as exc:
        raise UsageError(f"session 必须为整数或 interactive，收到: {session!r}") from exc


def window_station_info() -> dict[str, str | None]:
    """Current process window station / desktop names (best effort, read-only)."""
    if os.name != "nt":
        return {"window_station": None, "desktop": None}
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32.GetProcessWindowStation.restype = wintypes.HANDLE
        u32.GetThreadDesktop.restype = wintypes.HANDLE
        u32.GetThreadDesktop.argtypes = [wintypes.DWORD]
        u32.GetUserObjectInformationW.restype = wintypes.BOOL
        k32.GetCurrentThreadId.restype = wintypes.DWORD
    except Exception:
        return {"window_station": None, "desktop": None}

    UOI_NAME = 2

    def _name(handle: int | None) -> str | None:
        if not handle:
            return None
        # Use a fixed buffer: querying with NULL is not uniformly supported.
        for size in (256, 1024):
            buf = ctypes.create_unicode_buffer(size)
            need = wintypes.DWORD()
            try:
                if u32.GetUserObjectInformationW(
                    handle, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(need)
                ):
                    return buf.value or None
            except Exception:
                return None
        return None

    try:
        station = u32.GetProcessWindowStation()
        desktop = u32.GetThreadDesktop(k32.GetCurrentThreadId())
        return {"window_station": _name(station), "desktop": _name(desktop)}
    except Exception:
        return {"window_station": None, "desktop": None}


# ---------------------------------------------------------------------------
# Command / schtasks helpers (pure, easily testable)
# ---------------------------------------------------------------------------


def make_task_name(prefix: str = DEFAULT_TASK_PREFIX) -> str:
    return f"{prefix}-{os.getpid()}-{uuid.uuid4().hex[:10]}"


def _cmd_quote(path: Path | str) -> str:
    return '"' + str(path).replace('"', '""') + '"'


def build_cmd_wrapper(
    command: Sequence[str],
    *,
    out_path: Path | str,
    err_path: Path | str,
    code_path: Path | str,
    workdir: Path | str | None = None,
) -> str:
    """Return a ``.cmd`` script that runs ``command`` and captures its result.

    ``%`` is doubled in the command line because a ``.cmd`` file expands
    environment variables.  Capture paths are generated under the state/temp
    directory and are quoted normally.
    """
    argv = [str(token) for token in command]
    if not argv:
        raise UsageError("会话命令不能为空")
    command_line = subprocess.list2cmdline(argv).replace("%", "%%")
    lines = [
        "@echo off",
        "setlocal",
    ]
    if workdir is not None:
        lines.append(f"cd /d {_cmd_quote(workdir)}")
    lines.append(f"{command_line} > {_cmd_quote(out_path)} 2> {_cmd_quote(err_path)}")
    lines.append('set "VCLI_RC=%ERRORLEVEL%"')
    lines.append(f"> {_cmd_quote(code_path)} echo %VCLI_RC%")
    lines.append("exit /b %VCLI_RC%")
    return "\r\n".join(lines) + "\r\n"


def build_schtasks_create_argv(
    task_name: str,
    cmd_path: Path | str,
    *,
    elevated: bool = True,
) -> list[str]:
    """``schtasks /Create /SC ONCE /ST 00:00 /IT /RL HIGHEST|LIMITED /F``."""
    return [
        "schtasks.exe",
        "/Create",
        "/TN",
        str(task_name),
        "/TR",
        _cmd_quote(cmd_path),
        "/SC",
        "ONCE",
        "/ST",
        "00:00",
        "/IT",
        "/RL",
        "HIGHEST" if elevated else "LIMITED",
        "/F",
    ]


def build_schtasks_run_argv(task_name: str) -> list[str]:
    return ["schtasks.exe", "/Run", "/TN", str(task_name)]


def build_schtasks_delete_argv(task_name: str) -> list[str]:
    return ["schtasks.exe", "/Delete", "/TN", str(task_name), "/F"]


def _run_schtasks(argv: Sequence[str], *, timeout: float = 30.0) -> dict[str, Any]:
    proc = subprocess.run(
        list(argv),
        capture_output=True,
        text=False,
        check=False,
        timeout=timeout,
    )
    return {
        "argv": [str(x) for x in argv],
        "returncode": int(proc.returncode),
        "stdout": _decode_output(proc.stdout),
        "stderr": _decode_output(proc.stderr),
    }


def _write_cmd_file(path: Path, text: str) -> None:
    try:
        path.write_text(text, encoding="mbcs")
    except (LookupError, UnicodeEncodeError):
        path.write_text(text, encoding="utf-8", errors="replace")


def _read_capture(path: Path, *, max_bytes: int = 2_000_000) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    return _decode_output(raw[:max_bytes])


def _wait_for_exit_code(path: Path, timeout: float, poll_interval: float) -> int | None:
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        if path.is_file():
            text = _read_capture(path).strip()
            if text:
                try:
                    return int(text)
                except ValueError:
                    return None
        if time.monotonic() >= deadline:
            return None
        time.sleep(max(0.02, float(poll_interval)))


def plan_session_run(
    command: Sequence[str],
    *,
    session: Any = SESSION_INTERACTIVE,
    elevated: bool = True,
    task_name: str | None = None,
    workdir: Path | str | None = None,
) -> dict[str, Any]:
    """Describe the task/command that ``run_in_session`` would execute.

    This does not create files or call ``schtasks`` and never prompts for UAC.
    """
    argv = [str(token) for token in command]
    if not argv:
        raise UsageError("会话命令不能为空")
    tname = task_name or make_task_name()
    target = resolve_session(session)
    user = current_user()
    placeholder = Path(workdir or tempfile.gettempdir()) / f"{tname}.cmd"
    return {
        "task_name": tname,
        "command": argv,
        "command_line": subprocess.list2cmdline(argv),
        "session_requested": session,
        "session": target,
        "elevated": bool(elevated),
        "run_level": "HIGHEST" if elevated else "LIMITED",
        "user": user,
        "user_logged_on": is_user_logged_on(user),
        "schtasks_create_argv": build_schtasks_create_argv(tname, placeholder, elevated=elevated),
        "schtasks_run_argv": build_schtasks_run_argv(tname),
        "schtasks_delete_argv": build_schtasks_delete_argv(tname),
        "applied": False,
        "effect_tier": "previewed",
    }


def run_in_session(
    command: Sequence[str],
    *,
    session: Any = SESSION_INTERACTIVE,
    elevated: bool = True,
    timeout: float = 120.0,
    poll_interval: float = 0.25,
    task_name: str | None = None,
    workdir: Path | str | None = None,
) -> dict[str, Any]:
    """Run ``command`` in the interactive session through a temporary task.

    Returns a result dict on success (``returncode`` is the command's exit
    code).  Raises ``RuntimeFailure`` on task creation/run/timeout errors and
    always attempts to delete the task.  The target user must be logged on for
    ``/IT`` tasks to run at all; when logon state is positively ``False`` this
    refuses before creating anything.
    """
    _require_nt("run_in_session")
    argv = [str(token) for token in command]
    if not argv:
        raise UsageError("会话命令不能为空")
    target = resolve_session(session)
    if target is None:
        raise RuntimeFailure(
            "未找到活动交互会话（WTSGetActiveConsoleSessionId 返回无会话）；"
            "请确认目标用户已在物理控制台/交互桌面登录"
        )
    user = current_user()
    logged = is_user_logged_on(user)
    if logged is False:
        raise RuntimeFailure(
            f"用户 {user!r} 当前未登录交互会话，/IT 计划任务不会运行；"
            "请先在该用户桌面登录（或改用本地 direct 后端）"
        )

    tname = task_name or make_task_name()
    base = Path(workdir) if workdir is not None else Path(tempfile.mkdtemp(prefix="vcli-session-"))
    base.mkdir(parents=True, exist_ok=True)
    out_path = base / "stdout.txt"
    err_path = base / "stderr.txt"
    code_path = base / "exit_code.txt"
    cmd_path = base / "run.cmd"
    try:
        _write_cmd_file(
            cmd_path,
            build_cmd_wrapper(
                argv,
                out_path=out_path,
                err_path=err_path,
                code_path=code_path,
                workdir=workdir,
            ),
        )
    except OSError as exc:
        raise RuntimeFailure(f"写入会话临时命令失败: {exc}") from exc

    create_argv = build_schtasks_create_argv(tname, cmd_path, elevated=elevated)
    run_argv = build_schtasks_run_argv(tname)
    delete_argv = build_schtasks_delete_argv(tname)
    result: dict[str, Any] = {
        "task_name": tname,
        "session_requested": session,
        "session": target,
        "elevated": bool(elevated),
        "run_level": "HIGHEST" if elevated else "LIMITED",
        "user": user,
        "user_logged_on": logged,
        "command": argv,
        "command_line": subprocess.list2cmdline(argv),
        "cmd_path": str(cmd_path),
        "out_path": str(out_path),
        "err_path": str(err_path),
        "code_path": str(code_path),
        "schtasks_create_argv": create_argv,
        "schtasks_run_argv": run_argv,
        "schtasks_delete_argv": delete_argv,
        "applied": False,
        "returncode": None,
        "stdout": "",
        "stderr": "",
        "timed_out": False,
    }

    created = False
    failure: Exception | None = None
    try:
        create = _run_schtasks(create_argv)
        if create["returncode"] != 0:
            detail = (create["stderr"] or create["stdout"]).strip()
            raise RuntimeFailure(f"创建会话计划任务失败: {detail or 'schtasks /Create 返回非零'}")
        created = True

        started = _run_schtasks(run_argv)
        if started["returncode"] != 0:
            detail = (started["stderr"] or started["stdout"]).strip()
            raise RuntimeFailure(f"启动会话计划任务失败: {detail or 'schtasks /Run 返回非零'}")

        code = _wait_for_exit_code(code_path, timeout, poll_interval)
        result["stdout"] = _read_capture(out_path)
        result["stderr"] = _read_capture(err_path)
        if code is None:
            result["timed_out"] = True
            raise RuntimeFailure(
                f"会话命令在 {timeout:g}s 内未完成（任务 {tname}）",
                details=dict(result),
            )
        result.update({"applied": True, "returncode": int(code)})
    except Exception as exc:  # noqa: BLE001 - re-raised after cleanup
        failure = exc
    finally:
        if created:
            try:
                _run_schtasks(delete_argv)
            except Exception:
                pass

    if failure is not None:
        raise failure
    return result
