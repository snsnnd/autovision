"""On-demand Windows UAC elevation helper for vision_cli.

Only used when spawning an elevated host hits WinError 740 or sending Win32
messages across UIPI hits WinError 5 (ERROR_ACCESS_DENIED), or when ``--elevate``
is requested explicitly. Captures UTF-8 stdout/stderr and preserves exit codes
so ``--json`` callers still receive a single valid JSON object.
"""

from __future__ import annotations

import base64
import ctypes
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Sequence

from .errors import CliError

NO_ELEVATE_ENV = "VCLI_NO_ELEVATE"
ELEVATED_CHILD_ENV = "VCLI_ELEVATED_CHILD"


class ElevationRequiredError(CliError):
    """Raised when an operation requires Windows Administrator elevation."""

    returncode = 5
    phase = "runtime"


def is_admin() -> bool:
    """Return True if the current process has Windows Administrator privileges."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_process_elevated(pid: int) -> bool | None:
    """Best-effort check whether ``pid`` runs elevated (True/False), or None if unknown."""
    if os.name != "nt":
        return None
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    TOKEN_QUERY = 0x0008
    TokenElevation = 20

    class _TOKEN_ELEVATION(ctypes.Structure):
        _fields_ = [("TokenIsElevated", wintypes.DWORD)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.GetTokenInformation.restype = wintypes.BOOL
    adv.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]

    h_proc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h_proc:
        err = ctypes.get_last_error()
        if err == 5:  # ERROR_ACCESS_DENIED usually indicates higher integrity/elevation
            return True
        return None
    h_tok = wintypes.HANDLE()
    try:
        if not adv.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(h_tok)):
            err = ctypes.get_last_error()
            return True if err == 5 else None
        elev = _TOKEN_ELEVATION()
        ret_len = wintypes.DWORD()
        if not adv.GetTokenInformation(
            h_tok, TokenElevation, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len)
        ):
            return None
        return bool(elev.TokenIsElevated)
    finally:
        if h_tok.value:
            k32.CloseHandle(h_tok)
        k32.CloseHandle(h_proc)


def strip_elevation_flags(argv: Sequence[str]) -> list[str]:
    """Remove ``--elevate`` and ``--no-elevate`` before building child argv."""
    return [tok for tok in argv if tok not in ("--elevate", "--no-elevate")]


def _shell_execute_runas(executable: str, params: str, directory: str) -> tuple[int, int, bytes]:
    """Launch an elevated Python wrapper via ShellExecuteExW and capture combined output.

    Returns ``(win32_error_or_0, exit_code, captured_stdout_stderr_bytes)``.
    Note: ``win32_error == 1223`` means the user cancelled the UAC prompt.
    """
    from ctypes import wintypes

    class _SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", ctypes.c_ulong),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIcon", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    try:
        fg = ctypes.windll.user32.GetForegroundWindow()
    except Exception:
        fg = None
    sei.hwnd = fg
    sei.lpVerb = "runas"
    sei.lpFile = executable
    sei.lpParameters = params
    sei.lpDirectory = directory
    sei.nShow = 1  # SW_SHOWNORMAL so Windows UAC (especially when PromptOnSecureDesktop=0) surfaces cleanly

    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.get_last_error() or k32.GetLastError() or 1
        return int(err), (1223 if int(err) == 1223 else 5), b""

    try:
        k32.WaitForSingleObject(sei.hProcess, 0xFFFFFFFF)
        code = wintypes.DWORD()
        k32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        return 0, int(code.value), b""
    finally:
        if sei.hProcess:
            k32.CloseHandle(sei.hProcess)


def _write_captured_bytes(stream: object, data: bytes) -> None:
    raw = getattr(stream, "buffer", None)
    if raw is not None:
        stream.flush()  # type: ignore[attr-defined]
        raw.write(data)
        raw.flush()
        return
    stream.write(data.decode("utf-8", errors="replace"))  # type: ignore[attr-defined]
    stream.flush()  # type: ignore[attr-defined]


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _build_relaunch_launch(
    argv: Sequence[str],
    *,
    work_dir: str,
    out_path: Path,
    module: str = "vision_cli",
) -> tuple[str, str]:
    """Return ``(executable, lpParameters)`` for elevated ``ShellExecuteExW('runas')``."""
    clean = [*strip_elevation_flags(argv), "--no-elevate"]
    if getattr(sys, "frozen", False):
        args_ps = ", ".join(_ps_quote(tok) for tok in clean)
        ps_script = (
            f"$env:VCLI_ELEVATED_CHILD = '1'\n"
            f"$env:VCLI_NO_ELEVATE = '1'\n"
            f"[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            f"$OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            f"Set-Location -LiteralPath {_ps_quote(work_dir)}\n"
            f"$argsList = @({args_ps})\n"
            f"& {_ps_quote(sys.executable)} @argsList *> {_ps_quote(str(out_path))}\n"
            f"exit $LASTEXITCODE\n"
        )
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        return "powershell.exe", f"-NoProfile -WindowStyle Hidden -EncodedCommand {encoded}"

    command = [sys.executable, "-X", "utf8", "-m", module, *clean]
    wrapper = (
        "import os, subprocess, sys\n"
        f"env = os.environ.copy()\n"
        f"env[{ELEVATED_CHILD_ENV!r}] = '1'\n"
        f"env[{NO_ELEVATE_ENV!r}] = '1'\n"
        f"flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)\n"
        f"with open({str(out_path)!r}, 'wb') as output:\n"
        f"    res = subprocess.run({command!r}, cwd={work_dir!r}, env=env, "
        f"stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, creationflags=flags)\n"
        "sys.exit(res.returncode)\n"
    )
    return sys.executable, subprocess.list2cmdline(["-X", "utf8", "-c", wrapper])


def relaunch(
    argv: Sequence[str],
    *,
    cwd: Path | str | None = None,
    as_json: bool = False,
    module: str = "vision_cli",
) -> tuple[int, str, bytes]:
    """Re-run ``python -m <module> <argv> --no-elevate`` (or frozen ``vcli.exe``) as Administrator.

    Returns ``(returncode, error_message_if_failed, captured_output_bytes)``.
    In ``as_json`` mode, stdout of the elevated child is written directly when it
    succeeded in running, while UAC cancellation/failure returns ``(code, err, b"")``
    so the caller can emit a valid JSON error envelope.
    """
    if os.name != "nt":
        return 5, "仅 Windows 支持 UAC 提权执行", b""

    work_dir = str(Path(cwd).resolve()) if cwd else os.getcwd()
    out_tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".vcli.out")
    out_path = Path(out_tmp.name)
    out_tmp.close()

    launch_exe, params = _build_relaunch_launch(argv, work_dir=work_dir, out_path=out_path, module=module)
    win_err, exit_code, _ = _shell_execute_runas(launch_exe, params, work_dir)
    captured = b""
    try:
        if out_path.is_file():
            captured = out_path.read_bytes()
    finally:
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass

    if win_err == 1223:
        return 1223, "已取消 Windows UAC 管理员授权，命令未执行", b""
    if win_err != 0:
        return 5, f"Windows UAC 提权失败（错误码 {win_err}）", b""

    if captured:
        _write_captured_bytes(sys.stdout, captured)
    elif as_json:
        return exit_code or 5, f"提权子进程未输出 JSON（退出码 {exit_code}）", b""
    return exit_code, "", captured
