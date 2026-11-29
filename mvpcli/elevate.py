# -*- coding: utf-8 -*-
"""按需提权：用 UAC 重新启动自己，并保留输出与退出码。

只用于确实需要管理员的操作（给已提权的 MVPlatform 发窗口消息）。
不建议让整个 CLI 常驻管理员，原因见 README 的说明。
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
from ctypes import wintypes


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY), ("dwHotKey", wintypes.DWORD),
        ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
    ]


SEE_MASK_NOCLOSEPROCESS = 0x00000040


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _write_relaunched_output(data: bytes) -> None:
    """转发管理员子进程输出，同时兼容 JSON 捕获使用的 StringIO。"""
    stream = sys.stdout
    raw = getattr(stream, "buffer", None)
    if raw is not None:
        stream.flush()
        raw.write(data)
        raw.flush()
        return
    stream.write(data.decode("utf-8", errors="replace"))
    stream.flush()


def relaunch(argv: list[str]) -> int:
    """以管理员身份重跑当前命令；UAC 被取消时返回 1223。"""
    out = tempfile.NamedTemporaryFile(delete=False, suffix=".log")
    out.close()
    command = [sys.executable, "-X", "utf8", "-m", "mvpcli"] + argv
    wrapper = (
        "import subprocess, sys\n"
        "with open(%r, 'wb') as output:\n"
        "    result = subprocess.run(%r, cwd=%r, stdout=output, stderr=subprocess.STDOUT)\n"
        "sys.exit(result.returncode)\n"
    ) % (out.name, command, os.getcwd())
    params = subprocess.list2cmdline(["-X", "utf8", "-c", wrapper])

    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = sys.executable
    sei.lpParameters = params
    sei.lpDirectory = os.getcwd()
    sei.nShow = 1

    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.get_last_error() or ctypes.windll.kernel32.GetLastError()
        try:
            os.unlink(out.name)
        except OSError:
            pass
        if err == 1223:
            print("已取消管理员授权，命令未执行。", file=sys.stderr)
            return 1223
        print("提权失败（错误码 %s）。" % err, file=sys.stderr)
        return 1

    ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, 0xFFFFFFFF)
    code = wintypes.DWORD()
    ctypes.windll.kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
    ctypes.windll.kernel32.CloseHandle(sei.hProcess)

    try:
        with open(out.name, "rb") as stream:
            data = stream.read()
    finally:
        try:
            os.unlink(out.name)
        except OSError:
            pass
    _write_relaunched_output(data)
    return int(code.value)
