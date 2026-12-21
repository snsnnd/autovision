"""Lazy-imported Windows process, cfg, log, and background UI helpers for MVPlatform."""

from __future__ import annotations

import ctypes
import datetime
import os
import re
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import psutil

from .config import RuntimeConfig
from .elevate import ElevationRequiredError, is_admin, is_process_elevated
from .errors import ConflictError, RuntimeFailure, UsageError, ValidationError
from . import host_client as hc
from . import native_client as nc
from . import xml_store as xs

WM_CLOSE = 0x0010
WM_SETTEXT = 0x000C
WM_GETTEXT = 0x000D
WM_COMMAND = 0x0111
BM_CLICK = 0x00F5

IDOK = 1
IDCANCEL = 2
IDYES = 6
IDNO = 7
ID_FILE_OPEN = 57601
IDC_EDIT_FILENAME = 1045

SMTO_ABORTIFHUNG = 0x0002

SW_HIDE = 0
SW_SHOWMINNOACTIVE = 7
SW_RESTORE = 9
SWP_SHOWWINDOW = 0x0040
STARTF_USESHOWWINDOW = 0x00000001

ERROR_ACCESS_DENIED = 5
ERROR_ELEVATION_REQUIRED = 740

_CFG_ENCODINGS = ("utf-8-sig", "utf-8", "gbk")
_CRASH_WORDS = ("minidump", "出了点小问题", "程序错误", "unhandled exception")
_REJECT_WORDS = ("为空", "无法打开", "不存在", "加载失败", "打开失败")
_LOGIN_ERROR_WORDS = ("初始化失败", "登录失败", "失败", "错误", "没有管理员权限")
_OPEN_FAIL_LOG_MARKERS = ("CMarkupPlus 恢复文件失败",)

CREATE_BREAKAWAY_FROM_JOB = 0x01000000

_USER32_SINGLETON = None


def _user32():
    global _USER32_SINGLETON
    if _USER32_SINGLETON is None:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.GetDlgItem.restype = wintypes.HWND
        u32.GetDlgCtrlID.argtypes = [wintypes.HWND]
        u32.GetDlgCtrlID.restype = ctypes.c_int
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.IsWindowEnabled.argtypes = [wintypes.HWND]
        u32.IsWindowEnabled.restype = wintypes.BOOL
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD
        u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u32.GetWindowTextLengthW.restype = ctypes.c_int
        u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetWindowTextW.restype = ctypes.c_int
        u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.restype = ctypes.c_int
        # EnumWindows/EnumChildWindows take a Python callback; leave their
        # argtypes unset so CFUNCTYPE pointers convert as before.
        u32.EnumWindows.restype = wintypes.BOOL
        u32.EnumChildWindows.restype = wintypes.BOOL
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        u32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        u32.SetWindowPos.restype = wintypes.BOOL
        u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u32.GetWindowRect.restype = wintypes.BOOL
        u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u32.PostMessageW.restype = wintypes.BOOL
        u32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        u32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
        u32.GetMenu.argtypes = [wintypes.HWND]
        u32.GetMenu.restype = wintypes.HMENU
        u32.GetSubMenu.argtypes = [wintypes.HMENU, ctypes.c_int]
        u32.GetSubMenu.restype = wintypes.HMENU
        u32.GetMenuItemCount.argtypes = [wintypes.HMENU]
        u32.GetMenuItemCount.restype = ctypes.c_int
        u32.GetMenuItemID.argtypes = [wintypes.HMENU, ctypes.c_int]
        u32.GetMenuItemID.restype = wintypes.UINT
        u32.GetMenuStringW.argtypes = [
            wintypes.HMENU, wintypes.UINT, wintypes.LPWSTR, ctypes.c_int, wintypes.UINT,
        ]
        u32.GetMenuStringW.restype = ctypes.c_int
        _USER32_SINGLETON = u32
    return _USER32_SINGLETON


def _last_win_error() -> int:
    try:
        err = ctypes.get_last_error()
        if err:
            return int(err)
        return int(ctypes.windll.kernel32.GetLastError())
    except Exception:
        return 0


def _ensure_uipi_for_procs(exe_path: Path, procs: list[psutil.Process]) -> None:
    """Fail fast with ElevationRequiredError if target host runs elevated while we do not."""
    if os.name != "nt" or not procs or is_admin():
        return
    for proc in procs:
        elev = is_process_elevated(proc.pid)
        if elev is True:
            raise ElevationRequiredError(
                f"{exe_path.name} (pid={proc.pid}) 正以管理员权限运行，当前终端受 UIPI 限制无法发送窗口消息 (WinError 5)"
            )


def target_paths(cfg: RuntimeConfig, target: str = "mvp") -> tuple[Path, Path]:
    if target == "mvp":
        return cfg.exe_path, cfg.cfg_path
    if target == "console":
        return cfg.bin_dir / "MVP_Console.exe", cfg.bin_dir / "MVP_Console.cfg"
    raise UsageError(f"不支持的宿主目标: {target}（可选 mvp / console）")


def running_processes(exe_path: Path) -> list[psutil.Process]:
    """Return running processes strictly matching ``exe_path``."""
    target = os.path.normcase(str(exe_path.resolve()))
    found: list[psutil.Process] = []
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            actual = proc.info.get("exe")
            if actual and os.path.normcase(str(Path(actual).resolve())) == target:
                found.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return found


def top_windows(pid: int) -> list[tuple[int, str, str, bool]]:
    """Return ``[(hwnd, title, class_name, visible)]`` for one PID."""
    u32 = _user32()
    rows: list[tuple[int, str, str, bool]] = []
    cb_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lp):
        wpid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        if wpid.value == pid:
            title_len = int(u32.GetWindowTextLengthW(hwnd) or 0)
            buf_size = max(512, title_len + 1)
            title_buf = ctypes.create_unicode_buffer(buf_size)
            cls_buf = ctypes.create_unicode_buffer(256)
            u32.GetWindowTextW(hwnd, title_buf, buf_size)
            u32.GetClassNameW(hwnd, cls_buf, 256)
            rows.append((int(hwnd), title_buf.value, cls_buf.value, bool(u32.IsWindowVisible(hwnd))))
        return True

    u32.EnumWindows(cb_type(cb), 0)
    return rows


def list_windows(pids: list[int] | tuple[int, ...] | None = None) -> list[dict[str, Any]]:
    """Enumerate top-level windows as JSON-ready rows.

    ``pids=None`` means every top-level window; otherwise only windows owned by
    one of ``pids`` are returned.  Read-only; safe to call when no host runs.
    """
    u32 = _user32()
    wanted = {int(pid) for pid in pids} if pids else None
    rows: list[dict[str, Any]] = []
    cb_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lp):
        wpid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        pid = int(wpid.value)
        if wanted is None or pid in wanted:
            title_len = int(u32.GetWindowTextLengthW(hwnd) or 0)
            buf_size = max(512, title_len + 1)
            title_buf = ctypes.create_unicode_buffer(buf_size)
            cls_buf = ctypes.create_unicode_buffer(256)
            u32.GetWindowTextW(hwnd, title_buf, buf_size)
            u32.GetClassNameW(hwnd, cls_buf, 256)
            rows.append({
                "hwnd": int(hwnd or 0),
                "title": title_buf.value,
                "class_name": cls_buf.value,
                "visible": bool(u32.IsWindowVisible(hwnd)),
                "enabled": bool(u32.IsWindowEnabled(hwnd)),
                "pid": pid,
            })
        return True

    u32.EnumWindows(cb_type(cb), 0)
    return rows


PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010


def _modules_via_psapi(pid: int) -> tuple[list[dict[str, str]] | None, str]:
    """Use EnumProcessModules/GetModuleFileNameExW; returns ``(rows, error)``."""
    if os.name != "nt":
        return None, "仅 Windows 支持模块枚举"
    try:
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
    except OSError as exc:
        return None, f"psapi 不可用: {exc}"
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    psapi.EnumProcessModules.restype = wintypes.BOOL
    psapi.EnumProcessModules.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.HMODULE),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    psapi.GetModuleFileNameExW.restype = wintypes.DWORD
    psapi.GetModuleFileNameExW.argtypes = [
        wintypes.HANDLE,
        wintypes.HMODULE,
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]

    handle = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, int(pid))
    if not handle:
        return None, f"OpenProcess 失败 (winerror={ctypes.get_last_error()})"
    try:
        needed = wintypes.DWORD()
        if not psapi.EnumProcessModules(handle, None, 0, ctypes.byref(needed)) or not needed.value:
            return None, f"EnumProcessModules 失败 (winerror={ctypes.get_last_error()})"
        count = max(1, int(needed.value) // ctypes.sizeof(wintypes.HMODULE))
        modules = (wintypes.HMODULE * count)()
        if not psapi.EnumProcessModules(
            handle, modules, ctypes.sizeof(modules), ctypes.byref(needed)
        ):
            return None, f"EnumProcessModules 读取失败 (winerror={ctypes.get_last_error()})"
        count = int(needed.value) // ctypes.sizeof(wintypes.HMODULE)
        rows: list[dict[str, str]] = []
        buf = ctypes.create_unicode_buffer(4096)
        for index in range(count):
            module = modules[index]
            if not module:
                continue
            length = psapi.GetModuleFileNameExW(handle, module, buf, len(buf))
            path = buf.value if length else ""
            rows.append({"name": Path(path).name if path else "", "path": path})
        return rows, ""
    finally:
        k32.CloseHandle(handle)


def _json_from_stdout(text: str) -> Any:
    import json

    stripped = (text or "").strip()
    if not stripped:
        return None
    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    try:
        return json.loads(stripped)
    except ValueError:
        return None


def _modules_via_powershell(pid: int, *, timeout: float = 20.0) -> tuple[list[dict[str, str]] | None, str]:
    from . import ui_scripts

    try:
        proc = subprocess.run(
            ui_scripts.powershell_argv(ui_scripts.modules_script(pid=pid)),
            capture_output=True,
            text=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"PowerShell Get-Process.Modules 失败: {exc}"
    decoder = lambda raw: (raw or b"").decode("utf-8", errors="replace")
    if proc.returncode != 0:
        return None, decoder(proc.stderr) or decoder(proc.stdout) or f"PowerShell 退出码 {proc.returncode}"
    payload = _json_from_stdout(decoder(proc.stdout))
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None, "PowerShell 未返回模块 JSON"
    rows: list[dict[str, str]] = []
    for item in payload.get("modules") or []:
        if isinstance(item, dict):
            rows.append({"name": str(item.get("name") or ""), "path": str(item.get("path") or "")})
    return rows, ""


def list_process_modules(pid: int, *, match: str | None = None) -> dict[str, Any]:
    """List loaded modules via psapi, falling back to PowerShell on access denial.

    Returns ``{"pid", "source", "modules", "count"}``.  Read-only.
    """
    rows, error = _modules_via_psapi(int(pid))
    source = "psapi"
    if rows is None:
        rows, ps_error = _modules_via_powershell(int(pid))
        source = "powershell"
        if rows is None:
            raise RuntimeFailure(
                f"读取进程 {pid} 已加载模块失败: psapi={error}; powershell={ps_error}",
                details={"pid": int(pid), "psapi_error": error, "powershell_error": ps_error},
            )
    if match:
        needle = str(match).casefold()
        rows = [
            row for row in rows
            if needle in row.get("name", "").casefold() or needle in row.get("path", "").casefold()
        ]
    return {"pid": int(pid), "source": source, "modules": rows, "count": len(rows)}


def child_windows(hwnd: int) -> list[tuple[int, str, str]]:
    """Return ``[(child_hwnd, text, class_name)]`` for direct/descendant child windows."""
    u32 = _user32()
    rows: list[tuple[int, str, str]] = []
    cb_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(child, _lp):
        title_len = int(u32.GetWindowTextLengthW(child) or 0)
        buf_size = max(512, title_len + 1)
        title_buf = ctypes.create_unicode_buffer(buf_size)
        cls_buf = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(child, title_buf, buf_size)
        u32.GetClassNameW(child, cls_buf, 256)
        rows.append((int(child), title_buf.value, cls_buf.value))
        return True

    u32.EnumChildWindows(hwnd, cb_type(cb), 0)
    return rows


def is_window_visible(hwnd: int) -> bool:
    return bool(_user32().IsWindowVisible(hwnd))


def ctrl_id(hwnd: int) -> int:
    try:
        return int(_user32().GetDlgCtrlID(hwnd))
    except Exception:
        return 0


def dlg_item(hwnd: int, control_id: int) -> int | None:
    try:
        item = _user32().GetDlgItem(hwnd, control_id)
        return int(item) if item else None
    except Exception:
        return None


def get_window_text(hwnd: int, timeout_ms: int = 2000) -> str:
    """Cross-process safe text read (works on Edit controls via WM_GETTEXT)."""
    u32 = _user32()
    buf = ctypes.create_unicode_buffer(4096)
    result = ctypes.c_size_t()
    sent = u32.SendMessageTimeoutW(
        hwnd,
        WM_GETTEXT,
        len(buf),
        ctypes.addressof(buf),
        SMTO_ABORTIFHUNG,
        timeout_ms,
        ctypes.byref(result),
    )
    if sent:
        return buf.value
    # Fallback for simple mocks or standard labels
    fallback_buf = ctypes.create_unicode_buffer(512)
    u32.GetWindowTextW(hwnd, fallback_buf, 512)
    return fallback_buf.value


def set_window_text(hwnd: int, text: str, timeout_ms: int = 2000) -> bool:
    u32 = _user32()
    buf = ctypes.create_unicode_buffer(text)
    result = ctypes.c_size_t()
    ctypes.set_last_error(0)
    sent = u32.SendMessageTimeoutW(
        hwnd,
        WM_SETTEXT,
        0,
        ctypes.addressof(buf),
        SMTO_ABORTIFHUNG,
        timeout_ms,
        ctypes.byref(result),
    )
    if not sent:
        if _last_win_error() == ERROR_ACCESS_DENIED and not is_admin():
            raise ElevationRequiredError("写入控件文本受 UIPI 限制 (WinError 5)，需要管理员权限")
        return False
    return bool(result.value)


def post_close(hwnd: int) -> bool:
    u32 = _user32()
    ctypes.set_last_error(0)
    ok = bool(u32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
    if not ok and _last_win_error() == ERROR_ACCESS_DENIED and not is_admin():
        raise ElevationRequiredError("发送 WM_CLOSE 受 UIPI 限制 (WinError 5)，需要管理员权限")
    return ok


def send_command(hwnd: int, cmd_id: int) -> None:
    u32 = _user32()
    ctypes.set_last_error(0)
    ok = u32.PostMessageW(hwnd, WM_COMMAND, cmd_id, 0)
    if ok == 0 or ok is False:
        err = _last_win_error()
        if err == ERROR_ACCESS_DENIED and not is_admin():
            raise ElevationRequiredError(f"发送 WM_COMMAND({cmd_id}) 受 UIPI 限制 (WinError 5)，需要管理员权限")
        raise RuntimeFailure(f"发送 WM_COMMAND({cmd_id}) 失败 (hwnd={hwnd}, winerror={err})")


def click_button(btn_hwnd: int, timeout_ms: int = 3000) -> bool:
    u32 = _user32()
    result = ctypes.c_size_t()
    ctypes.set_last_error(0)
    sent = u32.SendMessageTimeoutW(
        btn_hwnd,
        BM_CLICK,
        0,
        0,
        SMTO_ABORTIFHUNG,
        timeout_ms,
        ctypes.byref(result),
    )
    if not sent:
        if _last_win_error() == ERROR_ACCESS_DENIED and not is_admin():
            raise ElevationRequiredError("点击对话框按钮受 UIPI 限制 (WinError 5)，需要管理员权限")
        return False
    return True


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = wintypes.RECT()
    _user32().GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def is_iconic(hwnd: int) -> bool:
    return bool(_user32().IsIconic(hwnd))


def is_offscreen(rect: tuple[int, int, int, int]) -> bool:
    left, top, right, bottom = rect
    if right <= 0 or bottom <= 0:
        return True
    return left < -5000 or top < -5000


def bring_on_screen(exe_path: Path, *, width: int = 1280, height: int = 800) -> dict[str, Any] | None:
    """Restore an offscreen or minimized MVPlatform main window back onto the visible desktop."""
    u32 = _user32()
    best_hwnd: int | None = None
    best_area = -1
    for proc in running_processes(exe_path):
        for hwnd, title, _cls, visible in top_windows(proc.pid):
            if not visible or "MVPlatform" not in title:
                continue
            left, top, right, bottom = window_rect(hwnd)
            area = max(0, right - left) * max(0, bottom - top)
            if area > best_area:
                best_area = area
                best_hwnd = hwnd
    if best_hwnd is None:
        return None
    rect = window_rect(best_hwnd)
    left, top, right, bottom = rect
    if not is_offscreen(rect) and not is_iconic(best_hwnd):
        return {"hwnd": best_hwnd, "moved": False, "from": rect, "to": rect}
    u32.ShowWindow(best_hwnd, SW_RESTORE)
    time.sleep(0.15)
    w = width if right <= left else max(600, min(right - left, 2560))
    h = height if bottom <= top else max(400, min(bottom - top, 1440))
    moved = bool(u32.SetWindowPos(best_hwnd, 0, 40, 40, w, h, SWP_SHOWWINDOW))
    time.sleep(0.2)
    return {"hwnd": best_hwnd, "moved": moved, "from": rect, "to": window_rect(best_hwnd)}


def _detect_cfg_encoding(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return "utf-16"
    head = raw[:256]
    if head and head.count(b"\x00") * 100 >= len(head) * 30:
        return "utf-16-le" if head[1:2] == b"\x00" else "utf-16-be"
    for enc in _CFG_ENCODINGS:
        try:
            raw.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "gbk"


def read_cfg(cfg_path: Path) -> tuple[str, str]:
    if not cfg_path.is_file():
        raise UsageError(f"配置文件不存在: {cfg_path}")
    raw = cfg_path.read_bytes()
    enc = _detect_cfg_encoding(raw)
    try:
        return raw.decode(enc), enc
    except UnicodeDecodeError as exc:
        raise RuntimeFailure(f"无法按 {enc} 解码配置文件 {cfg_path}: {exc}") from exc


def cfg_values(cfg_path: Path) -> dict[str, str]:
    text, _enc = read_cfg(cfg_path)
    out: dict[str, str] = {}
    # Support both <Key><Val>...</Val></Key> and flat <Key>...</Key> / <Key/>
    for m in re.finditer(
        r"<([^\s/>]+)>\s*<Val>([\s\S]*?)</Val>\s*</\1>"
        r"|<([^\s/>]+)>\s*<Val\s*/>\s*</\3>"
        r"|<([^\s/>]+)>([^<]*)</\4>"
        r"|<([^\s/>]+)\s*/>",
        text,
    ):
        if m.group(1):
            out[m.group(1)] = m.group(2)
        elif m.group(3):
            out[m.group(3)] = ""
        elif m.group(4):
            out[m.group(4)] = m.group(5)
        elif m.group(6):
            out[m.group(6)] = ""
    return out


def cfg_set(
    cfg: RuntimeConfig,
    pairs: list[tuple[str, str]],
    *,
    apply: bool,
    target: str = "mvp",
) -> dict[str, Any]:
    exe_path, cfg_path = target_paths(cfg, target)
    text, enc = read_cfg(cfg_path)
    updated = text
    changes: list[dict[str, str]] = []
    for key, val in pairs:
        escaped_val = xml_escape(str(val))
        val_pat = re.compile(
            r"(<" + re.escape(key) + r">)(\s*)(?:<Val>([\s\S]*?)</Val>|<Val\s*/>)(\s*</" + re.escape(key) + r">)"
        )
        flat_pat = re.compile(
            r"<" + re.escape(key) + r">([^<]*)</" + re.escape(key) + r">|<" + re.escape(key) + r"\s*/>"
        )
        m_val = val_pat.search(updated)
        if m_val:
            old = m_val.group(3) or ""
            if old != val:
                updated = val_pat.sub(
                    lambda mm, ev=escaped_val: f"{mm.group(1)}{mm.group(2)}<Val>{ev}</Val>{mm.group(4)}",
                    updated,
                    count=1,
                )
                changes.append({"key": key, "old": old, "new": val})
            continue
        m_flat = flat_pat.search(updated)
        if m_flat:
            old = m_flat.group(1) or ""
            if old != val:
                updated = flat_pat.sub(lambda _mm, k=key, ev=escaped_val: f"<{k}>{ev}</{k}>", updated, count=1)
                changes.append({"key": key, "old": old, "new": val})
            continue
        raise UsageError(f"配置项不存在: {key}")

    if updated == text:
        return {"applied": False, "unchanged": True, "changes": [], "path": str(cfg_path), "encoding": enc}
    if not apply:
        return {"applied": False, "unchanged": False, "changes": changes, "path": str(cfg_path), "encoding": enc}

    if running_processes(exe_path):
        raise ConflictError(f"{exe_path.name} 正在运行，写 cfg 前请先关闭")
    backup_dir, _fp = xs.backup_file(cfg_path, cfg.backup_dir, cfg_path.stem)
    xs.atomic_write_bytes(cfg_path, updated.encode(enc))
    return {
        "applied": True,
        "unchanged": False,
        "changes": changes,
        "path": str(cfg_path),
        "encoding": enc,
        "backup_dir": str(backup_dir),
    }


def _norm_btn_label(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").replace("&", "")).lower()


def _find_button(dlg_hwnd: int, labels: tuple[str, ...]) -> int | None:
    kids = child_windows(dlg_hwnd)
    norm_targets = tuple(lbl.lower() for lbl in labels)
    for h, text, cls in kids:
        if cls.lower() != "button":
            continue
        if not is_window_visible(h):
            continue
        norm = _norm_btn_label(text)
        if norm and any(t in norm for t in norm_targets):
            return h
    return None


def _click_dialog_confirm(dlg_hwnd: int, labels: tuple[str, ...], fallback_cmd_id: int = IDOK) -> str:
    btn = _find_button(dlg_hwnd, labels)
    if btn is not None and click_button(btn):
        return f"button:{btn}"
    item = dlg_item(dlg_hwnd, fallback_cmd_id)
    if item is not None and is_window_visible(item) and click_button(item):
        return f"dlg_item:{fallback_cmd_id}"
    send_command(dlg_hwnd, fallback_cmd_id)
    return f"wm_command:{fallback_cmd_id}"


def _wait_window(exe_path: Path, needle: str, timeout: float) -> int | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for proc in running_processes(exe_path):
            for hwnd, title, _cls, visible in top_windows(proc.pid):
                if visible and needle in title:
                    return hwnd
        time.sleep(0.3)
    return None


def _find_login_dialog(exe_path: Path) -> int | None:
    hidden_candidate: int | None = None
    for proc in running_processes(exe_path):
        for hwnd, title, cls, visible in top_windows(proc.pid):
            if "登录" not in title or "MVPlatform" in title:
                continue
            if visible:
                return hwnd
            if cls == "#32770" and hidden_candidate is None:
                hidden_candidate = hwnd
    return hidden_candidate


def _find_main_window(exe_path: Path) -> int | None:
    fallback: int | None = None
    for proc in running_processes(exe_path):
        for hwnd, title, cls, visible in top_windows(proc.pid):
            if "MVPlatform" not in title or cls == "#32770":
                continue
            if visible:
                return hwnd
            if fallback is None:
                fallback = hwnd
    return fallback


def _scan_popup_error(exe_path: Path, *, ignore_hwnds: set[int] | None = None, keywords: tuple[str, ...]) -> str | None:
    ignored = ignore_hwnds or set()
    for proc in running_processes(exe_path):
        for hwnd, title, cls, visible in top_windows(proc.pid):
            if not visible or hwnd in ignored:
                continue
            if any(w in title.lower() for w in _CRASH_WORDS):
                return f"平台崩溃提示: {title}"
            if cls != "#32770" or "登录" in title:
                continue
            kids = child_windows(hwnd)
            # Only treat dialogs without visible Edit boxes (message boxes) as error/reject popups.
            if any(c.lower() == "edit" and is_window_visible(h) for h, _t, c in kids):
                continue
            texts = [title] + [t for _h, t, c in kids if c.lower() == "static" and t]
            combined = " ".join(x.strip() for x in texts if x.strip())
            if any(k in combined.lower() for k in keywords):
                ok_btn = next((h for h, _t, c in kids if c.lower() == "button" and is_window_visible(h)), None)
                if ok_btn is not None:
                    try:
                        click_button(ok_btn)
                    except Exception:
                        pass
                return combined
    return None


def _dialog_project_text(project_path: Path, cfg: RuntimeConfig | None = None) -> str:
    """Use relative filename for projects inside `<bin_dir>/Project/`, full path otherwise."""
    if cfg is not None:
        try:
            default_proj_dir = (cfg.bin_dir / "Project").resolve()
            if project_path.resolve().parent == default_proj_dir:
                return project_path.name
        except OSError:
            pass
    return str(project_path)


def _find_open_dialog_controls(dlg_hwnd: int) -> tuple[int | None, int | None]:
    kids = child_windows(dlg_hwnd)
    vis_edits = [h for h, _t, cls in kids if cls.lower() == "edit" and is_window_visible(h)]
    edit_hwnd: int | None = None
    if vis_edits:
        edit_hwnd = next((h for h in vis_edits if ctrl_id(h) == IDC_EDIT_FILENAME), vis_edits[-1])
    else:
        item = dlg_item(dlg_hwnd, IDC_EDIT_FILENAME)
        if item is not None and is_window_visible(item):
            edit_hwnd = item
    ok_hwnd = _find_button(dlg_hwnd, ("确定", "打开", "ok")) or dlg_item(dlg_hwnd, IDOK)
    return edit_hwnd, ok_hwnd


def _wait_open_dialog(exe_path: Path, timeout: float) -> int | None:
    """Wait for the *visible* open-project dialog containing a visible Edit control.

    Excludes hidden ``CFileDialog`` templates, ``登录``, and message boxes so we never
    type into an invisible template window.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for proc in running_processes(exe_path):
            for hwnd, title, cls, visible in top_windows(proc.pid):
                if not visible or cls != "#32770":
                    continue
                if "登录" in title:
                    continue
                edit_hwnd, _ok_hwnd = _find_open_dialog_controls(hwnd)
                if edit_hwnd is not None:
                    return hwnd
        time.sleep(0.25)
    return None


def _set_dialog_edit_and_submit(
    dlg_hwnd: int,
    project_path: Path,
    *,
    cfg: RuntimeConfig | None = None,
) -> str:
    kids = child_windows(dlg_hwnd)
    edit_hwnd, ok_hwnd = _find_open_dialog_controls(dlg_hwnd)
    if edit_hwnd is None:
        # Backward-compatible fallback if test mocks child_windows without real HWND visibility
        all_edits = [h for h, _t, cls in kids if cls.lower() == "edit"]
        if not all_edits:
            raise RuntimeFailure("未能在打开工程对话框中找到文件路径输入框")
        edit_hwnd = all_edits[-1]

    dialog_text = _dialog_project_text(project_path, cfg)
    verified = False
    last_readback = ""
    for _attempt in range(2):
        set_window_text(edit_hwnd, dialog_text)
        time.sleep(0.12)
        last_readback = get_window_text(edit_hwnd).strip()
        if last_readback.casefold() == dialog_text.casefold():
            verified = True
            break
    if not verified:
        raise RuntimeFailure(
            f"打开工程对话框文件名写入校验失败: expected={dialog_text!r}, actual={last_readback!r}"
        )

    if ok_hwnd is not None and click_button(ok_hwnd):
        return dialog_text
    send_command(dlg_hwnd, IDOK)
    return dialog_text


def _title_matches_project(title: str, proj_path: Path) -> bool:
    for sep in (" - ", "－"):
        if sep in title:
            suffix = title.split(sep, 1)[1].strip().casefold()
            if suffix in {proj_path.name.casefold(), proj_path.stem.casefold()}:
                return True
    return False


def _window_project_matches(exe_path: Path, proj_path: Path) -> bool:
    for proc in running_processes(exe_path):
        try:
            for _hwnd, title, cls, _visible in top_windows(proc.pid):
                if cls != "#32770" and _title_matches_project(title, proj_path):
                    return True
        except Exception:
            continue
    return False


def _find_main_menu_command(hwnd: int, labels: tuple[str, ...]) -> tuple[int, str] | None:
    """Find a top-level/submenu command ID by normalized label (MVP menu labels)."""
    try:
        u32 = _user32()
    except Exception:
        return None
    MF_BYPOSITION = 0x00000400

    def walk(menu: Any, depth: int = 0) -> tuple[int, str] | None:
        if not menu or depth > 4:
            return None
        try:
            count = int(u32.GetMenuItemCount(menu))
        except Exception:
            return None
        for index in range(max(0, count)):
            buf = ctypes.create_unicode_buffer(256)
            try:
                u32.GetMenuStringW(menu, index, buf, 256, MF_BYPOSITION)
            except Exception:
                buf.value = ""
            sub = u32.GetSubMenu(menu, index)
            if sub:
                found = walk(sub, depth + 1)
                if found is not None:
                    return found
                continue
            try:
                item_id = int(u32.GetMenuItemID(menu, index))
            except Exception:
                continue
            if not item_id or item_id == 0xFFFFFFFF:
                continue
            label = buf.value
            norm = _norm_btn_label(label)
            if norm and any(target.lower() in norm for target in labels):
                return item_id, label
        return None

    try:
        menu = u32.GetMenu(hwnd)
    except Exception:
        return None
    if not menu:
        return None
    return walk(menu)


def _start_project_via_menu(exe_path: Path) -> dict[str, Any]:
    """Send MVPlatform's 启动工程 command when WebApi only listens after running.

    Newer MFC menu bars expose entries via GetMenu(); the older kernel uses a
    CMFCMenuBar and the command ID from menu resource 129 (启动工程 = 32880).
    """
    main_hwnd = _find_main_window(exe_path)
    if main_hwnd is None:
        raise RuntimeFailure("未找到 MVPlatform 主窗口，无法通过菜单启动工程")
    labels = ("启动工程", "开始运行", "启动")
    found = _find_main_menu_command(main_hwnd, labels)
    if found is None:
        # Menu resource 129 command IDs are stable across the MVP 2.x builds.
        cmd_id, label, method = 32880, "启动工程", "wm_command_fallback"
    else:
        cmd_id, label = found
        method = "menu_command"
    send_command(main_hwnd, cmd_id)
    return {"method": method, "main_hwnd": main_hwnd, "command_id": cmd_id, "label": label}


def _ensure_project_runtime(
    exe_path: Path,
    cfg: RuntimeConfig,
    proj_path: Path,
    *,
    target: str,
    run: bool,
    webapi_port: int | None,
    allow_empty: bool,
    base: str | None = None,
    pid: int | None = None,
    use_start_project: bool = False,
    initial_wait_s: float = 10.0,
    auto_start_cameras: bool = True,
) -> tuple[str, Any, list[dict[str, Any]], dict[str, Any] | None]:
    menu_started: dict[str, Any] | None = None
    open_fallback: dict[str, Any] | None = None
    if base is None:
        try:
            base = _discover_webapi_with_retry(
                exe_path, cfg=cfg, port=webapi_port, wait_s=initial_wait_s,
            )
        except RuntimeFailure as first_error:
            if not (run and target == "mvp"):
                raise
            # Some older kernels ignore StartProject and open an empty main
            # window. If a main window exists without the bound project title,
            # use the regular open dialog first; WebApi then comes up.
            if _find_main_window(exe_path) is not None and not _window_project_matches(exe_path, proj_path):
                try:
                    open_fallback = open_project(
                        cfg, str(proj_path), target=target, backend="auto", timeout=40.0,
                    )
                    base = _discover_webapi_with_retry(
                        exe_path, cfg=cfg, port=webapi_port, wait_s=12.0,
                    )
                except Exception as open_exc:
                    if not _window_project_matches(exe_path, proj_path):
                        raise RuntimeFailure(
                            f"{first_error}；尝试通过打开工程对话框加载失败: {open_exc}",
                            details={"phase": "project_open", "ports": hc.listening_ports_for_exe(exe_path)},
                        ) from first_error
            if base is None:
                try:
                    menu_started = _start_project_via_menu(exe_path)
                    base = _discover_webapi_with_retry(
                        exe_path, cfg=cfg, port=webapi_port,
                        wait_s=max(45.0, initial_wait_s),
                    )
                except Exception as menu_exc:
                    raise RuntimeFailure(
                        f"{first_error}；尝试通过宿主菜单启动工程失败: {menu_exc}",
                        details={"phase": "menu_start", "ports": hc.listening_ports_for_exe(exe_path)},
                    ) from first_error
    if use_start_project and pid is not None and nc.is_native_url(base):
        if not any(ep["pid"] == pid and ep["port"] == nc.NATIVE_TCP_PORT
                   for ep in hc.listening_endpoints_for_exe(exe_path)):
            raise RuntimeFailure("无法确认 18066 属于本次启动的宿主", details={"pid": pid})
    ident = hc.get_attributes(base, ["组件管理器.当前工程名称", "组件管理器.工作状态"])
    actual_name = str(ident.get("组件管理器.当前工程名称") or "").strip()
    expected = {proj_path.name.casefold(), proj_path.stem.casefold()}
    if Path(actual_name).name.casefold() not in expected:
        raise RuntimeFailure(
            f"宿主返回当前工程 {actual_name!r} 与目标 {proj_path.name!r} 不一致，拒绝写入启停开关"
        )
    if (use_start_project or menu_started is not None) and not hc.get_components(base) and not allow_empty:
        raise RuntimeFailure(
            f"{exe_path.name} 已启动但工程 {proj_path.name} 的组件树为空，无法确认加载成功",
            details={"phase": "project_load", "pid": pid, "project": actual_name,
                     "components_count": 0, "exe": str(exe_path)},
        )
    work_state = ident.get("组件管理器.工作状态")
    cameras_started: list[dict[str, Any]] = []
    if run:
        if not _work_state_is_running(work_state):
            hc.set_attributes_verified(base, [("组件管理器.启停开关", "true")])
            deadline_run = time.monotonic() + 8.0
            while time.monotonic() < deadline_run:
                vals = hc.get_attributes(base, ["组件管理器.工作状态"])
                work_state = vals.get("组件管理器.工作状态")
                if _work_state_is_running(work_state):
                    break
                time.sleep(0.25)
        if not _work_state_is_running(work_state):
            raise RuntimeFailure(f"工程启动后未进入正在运行状态: {work_state!r}")
        if auto_start_cameras:
            cameras_started = _auto_start_cameras(base)
    return base, work_state, cameras_started, menu_started


def _attach_running_host(
    cfg: RuntimeConfig,
    exe_path: Path,
    proj_path: Path,
    *,
    target: str,
    run: bool,
    window_mode: str,
    allow_empty: bool,
    webapi_port: int | None,
    auto_start_cameras: bool,
    ensure_webapi: bool,
) -> dict[str, Any]:
    if target != "mvp":
        raise ConflictError(f"{exe_path.name} 已在运行，请先执行 host stop")
    if ensure_webapi:
        raise ConflictError("宿主已在运行，无法写入 WebApi 配置；请先 host stop")
    procs = running_processes(exe_path)
    if not procs:
        raise RuntimeFailure(f"{exe_path.name} 未在运行")
    _ensure_uipi_for_procs(exe_path, procs)
    _login_clicked, _main_hwnd = _confirm_login_and_wait_main(exe_path, timeout=20.0)
    base: str | None = None
    loaded = False
    try:
        base = hc.discover_base(exe_path, timeout=1.5, cfg=cfg)
    except RuntimeFailure:
        base = None
    if base is not None:
        try:
            ident = hc.get_attributes(base, ["组件管理器.当前工程名称", "组件管理器.工作状态"])
            actual = str(ident.get("组件管理器.当前工程名称") or "").strip()
            expected = {proj_path.name.casefold(), proj_path.stem.casefold()}
            loaded = bool(actual) and Path(actual).name.casefold() in expected
            if loaded and not allow_empty and not hc.get_components(base):
                loaded = False
        except RuntimeFailure:
            loaded = False
    opened = False
    open_info: dict[str, Any] = {"matched_by": "runtime"} if loaded else {}
    if not loaded:
        if not _window_project_matches(exe_path, proj_path):
            open_info = open_project(
                cfg, str(proj_path), target=target, backend="auto", timeout=40.0,
            )
            opened = True
            base = None
        else:
            open_info = {"matched_by": "window_title"}
            base = None
    base, work_state, cameras_started, menu_started = _ensure_project_runtime(
        exe_path,
        cfg,
        proj_path,
        target=target,
        run=run,
        webapi_port=webapi_port,
        allow_empty=allow_empty,
        base=base,
        pid=procs[0].pid,
        use_start_project=False,
        initial_wait_s=8.0,
        auto_start_cameras=auto_start_cameras,
    )
    if window_mode == "hidden":
        _hide_process_windows(exe_path)
    elif window_mode == "normal":
        bring_on_screen(exe_path)
    return {
        "started": False,
        "attached": True,
        "already_running": True,
        "target": target,
        "pid": procs[0].pid,
        "pids": [p.pid for p in procs],
        "exe": str(exe_path),
        "project": str(proj_path),
        "run": run,
        "window_mode": window_mode,
        "state": work_state,
        "opened": opened,
        **({"camera_started": cameras_started} if cameras_started else {}),
        **({"menu_start": menu_started} if menu_started else {}),
        **open_info,
        "load_method": "attach_open" if opened else "attach",
    }


def _confirm_login_and_wait_main(exe_path: Path, *, timeout: float = 25.0) -> tuple[bool, int]:
    """Handle the MFC startup ``登录`` modal if shown and wait until ``MVPlatform`` main frame is up."""
    deadline = time.monotonic() + timeout
    login_clicked = False
    while time.monotonic() < deadline:
        procs = running_processes(exe_path)
        if not procs:
            raise RuntimeFailure(f"{exe_path.name} 在登录/启动期间意外退出")
        _ensure_uipi_for_procs(exe_path, procs)

        err_msg = _scan_popup_error(exe_path, keywords=_LOGIN_ERROR_WORDS)
        if err_msg:
            raise RuntimeFailure(f"MVPlatform 登录/初始化失败: {err_msg}")

        main_hwnd = _find_main_window(exe_path)
        if main_hwnd is not None:
            return login_clicked, main_hwnd

        login_hwnd = _find_login_dialog(exe_path)
        if login_hwnd is not None and not login_clicked:
            _click_dialog_confirm(login_hwnd, ("确定", "ok"), IDOK)
            login_clicked = True
            time.sleep(0.4)
            continue

        time.sleep(0.3)

    raise RuntimeFailure("未等到 MVPlatform 主窗口出现")


def login_host(
    cfg: RuntimeConfig,
    *,
    target: str = "mvp",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Submit the MVPlatform startup ``登录`` dialog if waiting, or confirm already logged in."""
    if target != "mvp":
        raise UsageError(f"仅 MVPlatform 支持登录对话框操作，收到 target={target!r}")
    exe_path, _ = target_paths(cfg, target)
    procs = running_processes(exe_path)
    if not procs:
        raise RuntimeFailure(f"{exe_path.name} 未在运行，请先启动宿主")
    _ensure_uipi_for_procs(exe_path, procs)

    main_hwnd = _find_main_window(exe_path)
    login_hwnd = _find_login_dialog(exe_path)
    if main_hwnd is not None and login_hwnd is None:
        return {
            "logged_in": True,
            "already_logged_in": True,
            "target": target,
            "pids": [p.pid for p in procs],
            "main_hwnd": main_hwnd,
        }

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and login_hwnd is None:
        if not running_processes(exe_path):
            raise RuntimeFailure(f"{exe_path.name} 在等待登录框期间意外退出")
        main_hwnd = _find_main_window(exe_path)
        if main_hwnd is not None:
            return {
                "logged_in": True,
                "already_logged_in": True,
                "target": target,
                "pids": [p.pid for p in procs],
                "main_hwnd": main_hwnd,
            }
        login_hwnd = _find_login_dialog(exe_path)
        if login_hwnd is None:
            time.sleep(0.25)

    if login_hwnd is None:
        raise RuntimeFailure("未找到标题含“登录”的对话框（可能已登录或窗口尚未就绪）")

    method = _click_dialog_confirm(login_hwnd, ("确定", "ok"), IDOK)
    wait_deadline = time.monotonic() + max(timeout, 15.0)
    while time.monotonic() < wait_deadline:
        if not running_processes(exe_path):
            raise RuntimeFailure(f"{exe_path.name} 在提交登录后意外退出")
        err_msg = _scan_popup_error(exe_path, ignore_hwnds={login_hwnd}, keywords=_LOGIN_ERROR_WORDS)
        if err_msg:
            raise RuntimeFailure(f"MVPlatform 登录/初始化失败: {err_msg}")
        main_hwnd = _find_main_window(exe_path)
        if main_hwnd is not None:
            return {
                "logged_in": True,
                "already_logged_in": False,
                "target": target,
                "pids": [p.pid for p in procs],
                "login_hwnd": login_hwnd,
                "main_hwnd": main_hwnd,
                "method": method,
            }
        time.sleep(0.3)

    raise RuntimeFailure("已点击登录确定，但超时未等到 MVPlatform 主窗口出现")


def _today_log_path(cfg: RuntimeConfig) -> Path:
    return cfg.log_dir / f"{datetime.datetime.now().strftime('%Y%m%d')}.log"


def _log_size(cfg: RuntimeConfig) -> int:
    try:
        return _today_log_path(cfg).stat().st_size
    except OSError:
        return 0


def _new_log_lines(cfg: RuntimeConfig, since: int) -> list[str]:
    try:
        raw = _today_log_path(cfg).read_bytes()
    except OSError:
        return []
    return raw[max(0, since) :].decode("gbk", errors="replace").splitlines()


def _wait_project_loaded(
    exe_path: Path,
    proj_path: Path,
    *,
    cfg: RuntimeConfig | None = None,
    log_before: int = 0,
    timeout: float = 40.0,
    ignore_hwnds: set[int] | None = None,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    expected = {proj_path.name.casefold(), proj_path.stem.casefold()}
    while time.monotonic() < deadline:
        procs = running_processes(exe_path)
        if not procs:
            raise RuntimeFailure(f"{exe_path.name} 在打开工程 {proj_path.name} 期间意外退出")

        reject_msg = _scan_popup_error(exe_path, ignore_hwnds=ignore_hwnds, keywords=_REJECT_WORDS + _CRASH_WORDS)
        if reject_msg:
            raise RuntimeFailure(f"MVPlatform 拒绝打开工程或发生错误: {reject_msg}")

        if cfg is not None:
            new_lines = _new_log_lines(cfg, log_before)
            for marker in _OPEN_FAIL_LOG_MARKERS:
                if any(marker in line for line in new_lines):
                    outside_hint = ""
                    try:
                        if proj_path.resolve().parent != (cfg.bin_dir / "Project").resolve():
                            outside_hint = f"（目标工程位于 {proj_path.parent}，不在 {cfg.bin_dir / 'Project'} 下；MVPlatform 原生文件打开通常只解析 bin_win64\\Project 下的工程）"
                    except OSError:
                        pass
                    raise RuntimeFailure(f"MVPlatform 日志报告工程加载失败 ({marker}){outside_hint}")

        for p in procs:
            for hwnd, title, _cls, _vis in top_windows(p.pid):
                if _title_matches_project(title, proj_path):
                    return {"matched_by": "window_title", "title": title, "hwnd": hwnd}

        # Fallback: WebApi may already report the loaded project even while iconic/hidden
        for port in hc.listening_ports_for_exe(exe_path):
            if port == nc.NATIVE_TCP_PORT:
                continue
            try:
                base = hc.base_of(port)
                vals = hc.get_attributes(base, ["组件管理器.当前工程名称"])
                actual = str(vals.get("组件管理器.当前工程名称") or "").strip()
                if actual and Path(actual).name.casefold() in expected or actual.casefold() in expected:
                    return {"matched_by": "webapi", "base": base, "project": actual}
            except RuntimeFailure:
                continue

        time.sleep(0.35)
    raise RuntimeFailure(f"{int(timeout)} 秒内主窗口与 WebApi 均未确认加载工程 {proj_path.stem}")


def capture_desktop(
    out: str | Path,
    *,
    session: Any = "interactive",
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Capture the interactive desktop to ``out`` as PNG (read-only evidence).

    If the current process already runs in the target session the System.Drawing
    helper runs locally; otherwise it runs through ``session_runner`` in the
    active interactive session (session 0 -> session 1 is the common case).
    """
    from . import session_runner, ui_scripts

    out_path = Path(out).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    target = session_runner.resolve_session(session)
    if target is None:
        raise RuntimeFailure("未找到活动交互会话，无法抓取桌面")
    current = session_runner.current_session_id()
    argv = ui_scripts.powershell_argv(ui_scripts.capture_screenshot_script(str(out_path)))
    mode = "direct"
    if current is not None and int(current) == int(target):
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=False,
                timeout=max(10.0, float(timeout)),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeFailure(f"本会话桌面抓图失败: {exc}") from exc
        stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
        returncode = int(proc.returncode)
    else:
        mode = "scheduled_task"
        run = session_runner.run_in_session(
            argv,
            session=target,
            elevated=True,
            timeout=max(20.0, float(timeout) + 20.0),
        )
        stdout = str(run.get("stdout") or "")
        stderr = str(run.get("stderr") or "")
        returncode = int(run.get("returncode") or 0)
    if returncode != 0:
        raise RuntimeFailure(
            f"桌面抓图失败 (mode={mode}, exit={returncode}): {stderr.strip() or stdout.strip() or '无输出'}"
        )
    if not out_path.is_file():
        raise RuntimeFailure(f"桌面抓图未生成文件: {out_path}")
    size = out_path.stat().st_size
    if size <= 0:
        raise RuntimeFailure(f"桌面抓图为空文件: {out_path}")
    return {
        "ok": True,
        "out": str(out_path),
        "session": int(target),
        "mode": mode,
        "size": size,
        "stdout": stdout.strip(),
    }


def _should_fallback_to_powershell(message: str) -> bool:
    return (
        "未能打开 MVPlatform 文件选择对话框" in message
        or re.search(r"未等到.*主窗口", message) is not None
    )


def _open_project_native(
    cfg: RuntimeConfig,
    project: str,
    *,
    target: str = "mvp",
    submit: bool = True,
    timeout: float = 40.0,
) -> dict[str, Any]:
    """Open ``project`` through in-process Win32 messages (original behavior)."""
    if target != "mvp":
        raise UsageError(f"仅 MVPlatform 支持窗口打开工程，收到 target={target!r}")
    proj_path = cfg.resolve_project_file(project)
    if not proj_path.is_file():
        raise UsageError(f"目标工程不存在: {proj_path}")

    exe_path, _ = target_paths(cfg, target)
    procs = running_processes(exe_path)
    if not procs:
        raise RuntimeFailure(f"{exe_path.name} 未在运行，请先执行 host start")
    _ensure_uipi_for_procs(exe_path, procs)

    login_done, main_hwnd = _confirm_login_and_wait_main(exe_path, timeout=20.0)
    time.sleep(0.4 if login_done else 0.1)

    send_command(main_hwnd, ID_FILE_OPEN)
    dlg = _wait_open_dialog(exe_path, 4.0)
    if not dlg:
        # Retry once cleanly in case MainFrame was still initializing idle handlers
        send_command(main_hwnd, ID_FILE_OPEN)
        dlg = _wait_open_dialog(exe_path, 12.0)
    if not dlg:
        raise RuntimeFailure("未能打开 MVPlatform 文件选择对话框")

    if not submit:
        kids = [
            {"hwnd": h, "id": ctrl_id(h), "class": cls, "text": txt, "visible": is_window_visible(h)}
            for h, txt, cls in child_windows(dlg)
        ]
        return {
            "opened": False,
            "submitted": False,
            "backend": "native",
            "dialog_hwnd": dlg,
            "project": str(proj_path),
            "dialog_text": _dialog_project_text(proj_path, cfg),
            "children": kids,
        }

    log_before = _log_size(cfg)
    dialog_text = _set_dialog_edit_and_submit(dlg, proj_path, cfg=cfg)
    loaded_info = _wait_project_loaded(
        exe_path,
        proj_path,
        cfg=cfg,
        log_before=log_before,
        timeout=timeout,
        ignore_hwnds={dlg},
    )
    return {
        "opened": True,
        "submitted": True,
        "backend": "native",
        "login_confirmed": login_done,
        "main_hwnd": main_hwnd,
        "dialog_hwnd": dlg,
        "dialog_text": dialog_text,
        "project": str(proj_path),
        **loaded_info,
    }


def _open_project_powershell(
    cfg: RuntimeConfig,
    project: str,
    *,
    target: str = "mvp",
    submit: bool = True,
    timeout: float = 40.0,
) -> dict[str, Any]:
    """Drive the login/open dialogs from the interactive session via a task.

    This is the fallback when the CLI process runs in session 0 (SSH/service)
    while MVPlatform runs in the console session.  Verification still uses the
    normal native/WebApi probe; the script's observed window title is accepted
    as supplementary evidence when cross-session window enumeration is blind.
    """
    from . import session_runner, ui_scripts

    if target != "mvp":
        raise UsageError(f"仅 MVPlatform 支持窗口打开工程，收到 target={target!r}")
    proj_path = cfg.resolve_project_file(project)
    if not proj_path.is_file():
        raise UsageError(f"目标工程不存在: {proj_path}")

    exe_path, _ = target_paths(cfg, target)
    procs = running_processes(exe_path)
    if not procs:
        raise RuntimeFailure(f"{exe_path.name} 未在运行，请先执行 host start")
    pid = procs[0].pid
    dialog_text = _dialog_project_text(proj_path, cfg)
    script_timeout = max(10, min(int(timeout), 45))
    script = ui_scripts.open_project_script(
        process_id=pid,
        project_text=dialog_text,
        project_leaf=proj_path.name,
        timeout_seconds=script_timeout,
        submit=submit,
    )
    log_before = _log_size(cfg)
    run = session_runner.run_in_session(
        ui_scripts.powershell_argv(script),
        session="interactive",
        elevated=True,
        timeout=max(float(timeout) + 30.0, script_timeout + 20.0),
    )
    info = _json_from_stdout(str(run.get("stdout") or ""))
    if not isinstance(info, dict):
        info = {}
    if int(run.get("returncode") or 0) != 0 or not info.get("ok"):
        detail = (
            info.get("popup_text")
            or info.get("stage")
            or str(run.get("stderr") or "").strip()
            or str(run.get("stdout") or "").strip()
        )
        raise RuntimeFailure(
            f"PowerShell 会话后端打开工程失败 (stage={info.get('stage') or 'unknown'}): {detail}",
            details={
                "backend": "powershell",
                "stage": info.get("stage"),
                "task_name": run.get("task_name"),
                "session": run.get("session"),
                "returncode": run.get("returncode"),
                "stdout": run.get("stdout"),
                "stderr": run.get("stderr"),
            },
        )

    base_payload = {
        "backend": "powershell",
        "session": run.get("session"),
        "task_name": run.get("task_name"),
        "login_confirmed": bool(info.get("login_clicked")),
        "main_hwnd": info.get("main_hwnd"),
        "dialog_hwnd": info.get("dialog_hwnd"),
        "project": str(proj_path),
        "dialog_text": dialog_text,
        "powershell_stage": info.get("stage"),
    }
    if not submit:
        return {
            "opened": False,
            "submitted": False,
            **base_payload,
        }

    try:
        loaded_info = _wait_project_loaded(
            exe_path,
            proj_path,
            cfg=cfg,
            log_before=log_before,
            timeout=min(float(timeout), 12.0),
        )
    except RuntimeFailure:
        title = str(info.get("title") or "")
        if info.get("loaded") and title and _title_matches_project(title, proj_path):
            loaded_info = {
                "matched_by": "powershell_window_title",
                "title": title,
                "hwnd": info.get("main_hwnd"),
            }
        else:
            raise
    return {
        "opened": True,
        "submitted": True,
        **base_payload,
        **loaded_info,
    }


def _check_detector_links(path: Path) -> None:
    """Reject a detector binding that crashes the SDK during attribute enumeration."""
    text = xs.read_text(path)
    if "<LinkAttr>" not in text:
        return
    for name in xs.unsafe_detector_links(xs.top_component_map(text)):
        raise ValidationError(
            f"{name}.用户注释 上的 LinkAttr 可能导致原生属性查询时宿主退出；"
            f"请先用 comp link {path.stem} {name}.用户注释 --clear 预览清除",
            details={"stage": "preflight", "project": str(path), "component": name},
        )


def open_project(
    cfg: RuntimeConfig,
    project: str,
    *,
    target: str = "mvp",
    submit: bool = True,
    timeout: float = 40.0,
    backend: str = "native",
) -> dict[str, Any]:
    """Open ``project`` inside an already running MVPlatform host.

    ``backend``: ``native`` (in-process Win32 messages, default), ``powershell``
    (interactive-session scheduled task), or ``auto`` (native first, fall back
    only on cross-session/open-dialog failures).
    """
    if backend not in ("native", "powershell", "auto"):
        raise UsageError(f"backend 必须为 native/powershell/auto，收到: {backend!r}")
    if submit:
        path = cfg.resolve_project_file(project)
        if path.is_file():
            _check_detector_links(path)
    if backend == "native":
        return _open_project_native(cfg, project, target=target, submit=submit, timeout=timeout)
    if backend == "powershell":
        return _open_project_powershell(cfg, project, target=target, submit=submit, timeout=timeout)
    try:
        return _open_project_native(cfg, project, target=target, submit=submit, timeout=timeout)
    except RuntimeFailure as exc:
        if not _should_fallback_to_powershell(str(exc)):
            raise
        fallback = _open_project_powershell(cfg, project, target=target, submit=submit, timeout=timeout)
        fallback["fallback_from"] = "native"
        fallback["native_error"] = str(exc)
        return fallback


def _discover_webapi_with_retry(
    exe_path: Path,
    *,
    cfg: RuntimeConfig | None = None,
    port: int | None = None,
    wait_s: float = 45.0,
    probe_timeout: float = 3.0,
) -> str:
    deadline = time.monotonic() + wait_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            return hc.discover_base(exe_path, port=port, timeout=probe_timeout, cfg=cfg)
        except RuntimeFailure as exc:
            last_err = exc
            time.sleep(0.5)
    if last_err is not None:
        raise last_err
    raise RuntimeFailure(f"未发现 {exe_path} 的 WebApi 监听端口")


def _work_state_is_running(value: Any) -> bool:
    """Accept native numeric state and legacy WebApi localized state values."""
    return hc.work_state_is_running(value)


def _auto_start_cameras(base: str) -> list[dict[str, Any]]:
    """Best-effort enable ``启停开关=true`` on any camera components so frames advance."""
    started: list[dict[str, Any]] = []
    try:
        comps = hc.get_components(base)
    except RuntimeFailure:
        return started
    cams = [name for name in comps if "相机" in name]
    for cam in cams:
        attr_key = f"{cam}.启停开关"
        try:
            cur = hc.get_attributes(base, [attr_key]).get(attr_key)
            if cur is None:
                continue
            if str(cur).strip().lower() == "true":
                started.append({"component": cam, "already_on": True})
                continue
            hc.set_attributes_verified(base, [(attr_key, "true")])
            started.append({"component": cam, "already_on": False, "enabled": True})
        except Exception as exc:
            started.append({"component": cam, "enabled": False, "error": str(exc)})
    return started


def _popen_host(exe_path: Path, cwd: Path, window_mode: str) -> subprocess.Popen[bytes]:
    startupinfo = subprocess.STARTUPINFO()
    if window_mode in ("minimized", "hidden"):
        # Start minimized without activating so the desktop/terminal keeps focus.
        startupinfo.dwFlags |= STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = SW_SHOWMINNOACTIVE
    base_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    streams = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if exe_path.name.casefold() == "mvp_console.exe":
        # Keep an independent input buffer for the SDK's interactive exit command.
        base_flags = subprocess.CREATE_NEW_CONSOLE
        streams = {}
    try:
        proc = subprocess.Popen(
            [str(exe_path)],
            cwd=str(cwd),
            startupinfo=startupinfo,
            creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB,
            **streams,
        )
        setattr(proc, "_vcli_job_detached", True)
        return proc
    except OSError as exc:
        if getattr(exc, "winerror", None) != ERROR_ACCESS_DENIED:
            raise
        proc = subprocess.Popen(
            [str(exe_path)],
            cwd=str(cwd),
            startupinfo=startupinfo,
            creationflags=base_flags,
            **streams,
        )
        setattr(proc, "_vcli_job_detached", False)
        return proc


def _hide_process_windows(exe_path: Path) -> int:
    u32 = _user32()
    hidden = 0
    for proc in running_processes(exe_path):
        for hwnd, title, _cls, visible in top_windows(proc.pid):
            if visible and title:
                u32.ShowWindow(hwnd, SW_HIDE)
                hidden += 1
    return hidden


def start_host(
    cfg: RuntimeConfig,
    *,
    target: str = "mvp",
    project: str | None = None,
    run: bool = False,
    ensure_webapi: bool = False,
    webapi_port: int | None = None,
    window_mode: str = "minimized",
    dry_run: bool = False,
    require_start_project: bool = False,
    auto_start_cameras: bool = True,
    allow_empty: bool = False,
) -> dict[str, Any]:
    if window_mode not in ("normal", "minimized", "hidden"):
        raise UsageError(f"window_mode 必须为 normal/minimized/hidden，收到: {window_mode}")
    if ensure_webapi and not project:
        raise UsageError("--ensure-webapi 必须与 --project 一起使用")
    if run and not project:
        raise UsageError("--run 需要同时指定 --project")

    exe_path, cfg_path = target_paths(cfg, target)
    if not exe_path.is_file():
        raise RuntimeFailure(f"宿主程序不存在: {exe_path}")

    proj_path = cfg.resolve_project_file(project) if project else None
    if proj_path is not None and not proj_path.is_file():
        raise UsageError(f"目标工程不存在: {proj_path}")
    if proj_path is not None:
        _check_detector_links(proj_path)
    bundled = proj_path is not None and proj_path == (cfg.bin_dir / "Project" / proj_path.name).resolve()
    if target == "console" and proj_path is not None and not bundled:
        raise UsageError("Console 按文件名加载工程，目标必须位于当前 bin-dir 的 Project 目录")

    cur_cfg = cfg_values(cfg_path) if cfg_path.is_file() else {}
    # StartProject is a filename, and AutoRun can start equipment before verification.
    use_start_project = bundled and (target == "console" or (
        cur_cfg.get("MVPServerIP") == "local" and cur_cfg.get("AutoRun") == "false"
        and "StartProject" in cur_cfg
    ))
    method = "StartProject" if use_start_project else ("dialog" if proj_path else None)
    if require_start_project and not use_start_project:
        raise ConflictError("启动配置已变化，无法安全使用 StartProject")
    if dry_run:
        return {
            "dry_run": True,
            "load_method": method,
            "target": target,
            "exe": str(exe_path),
            "project": str(proj_path) if proj_path else None,
            "run": run,
            "window_mode": window_mode,
            "ensure_webapi": ensure_webapi,
            "webapi_port": webapi_port,
        }

    if running_processes(exe_path):
        if project is not None and target == "mvp":
            return _attach_running_host(
                cfg, exe_path, proj_path, target=target, run=run,
                window_mode=window_mode, allow_empty=allow_empty,
                webapi_port=webapi_port, auto_start_cameras=auto_start_cameras,
                ensure_webapi=ensure_webapi,
            )
        raise ConflictError(f"{exe_path.name} 已在运行，请先执行 host stop")

    if ensure_webapi and proj_path is not None:
        from . import catalog

        tpl = catalog.find_webapi_template(cfg)
        if tpl is None:
            raise RuntimeFailure("未找到可用的 WebApi服务 模板工程")
        doc = xs.ProjectDocument.open(proj_path)
        doc.ensure_webapi(tpl, port=webapi_port or hc.DEFAULT_PORT)
        doc.commit(apply=True, backup_root=cfg.backup_dir, strict=True)

    if use_start_project:
        # A bare stem is echoed as the current project even when no XML was loaded.
        cfg_set(cfg, [("StartProject", proj_path.name)], apply=True, target=target)
    elif target == "mvp" and cur_cfg.get("StartProject"):
        cfg_set(cfg, [("StartProject", "")], apply=True, target="mvp")

    try:
        proc = _popen_host(exe_path, cfg.bin_dir, window_mode)
    except OSError as exc:
        if getattr(exc, "winerror", None) == ERROR_ELEVATION_REQUIRED:
            raise ElevationRequiredError(
                f"启动 {exe_path.name} 需要管理员权限 (WinError 740)"
            ) from exc
        raise RuntimeFailure(f"启动 {exe_path.name} 失败: {exc}") from exc

    # Catch immediate process termination before attempting UI or runtime probes.
    poll = getattr(proc, "poll", None)
    if callable(poll):
        exit_code = poll()
        if exit_code is not None:
            raise RuntimeFailure(
                f"{exe_path.name} 在启动阶段退出（exit_code={exit_code}）",
                details={"phase": "process_start", "pid": proc.pid, "exit_code": exit_code,
                         "exe": str(exe_path)},
            )

    if proj_path is None:
        if target == "mvp":
            try:
                _confirm_login_and_wait_main(exe_path, timeout=15.0)
            except Exception:
                # Non-blocking fallback when caller only wants bare process spawn
                pass
        if window_mode == "hidden":
            time.sleep(1.0)
            _hide_process_windows(exe_path)
        elif window_mode == "normal":
            bring_on_screen(exe_path)
        return {"started": True, "target": target, "pid": proc.pid, "exe": str(exe_path), "window_mode": window_mode}

    open_info: dict[str, Any] = {"load_method": method}
    if target == "mvp":
        _login_clicked, main_hwnd = _confirm_login_and_wait_main(exe_path, timeout=25.0)
    if method == "dialog":
        time.sleep(1.5)  # Allow CMainFrame toolbars & idle update handlers to finish setup

        send_command(main_hwnd, ID_FILE_OPEN)
        dlg = _wait_open_dialog(exe_path, 4.0)
        if not dlg:
            send_command(main_hwnd, ID_FILE_OPEN)
            dlg = _wait_open_dialog(exe_path, 12.0)
        if not dlg:
            raise RuntimeFailure("未能打开 MVPlatform 文件选择对话框")

        log_before = _log_size(cfg)
        dialog_text = _set_dialog_edit_and_submit(dlg, proj_path, cfg=cfg)
        loaded_info = _wait_project_loaded(
            exe_path,
            proj_path,
            cfg=cfg,
            log_before=log_before,
            timeout=40.0,
            ignore_hwnds={dlg},
        )
        open_info.update(dialog_text=dialog_text, **loaded_info)

    if target == "mvp" and window_mode == "normal":
        moved = bring_on_screen(exe_path)
        if moved:
            open_info["window_restore"] = moved

    work_state = None
    cameras_started: list[dict[str, Any]] = []
    menu_started: dict[str, Any] | None = None
    if run or use_start_project:
        base, work_state, cameras_started, menu_started = _ensure_project_runtime(
            exe_path,
            cfg,
            proj_path,
            target=target,
            run=run,
            webapi_port=webapi_port,
            allow_empty=allow_empty,
            base=None,
            pid=proc.pid,
            use_start_project=use_start_project,
            initial_wait_s=10.0 if run else 45.0,
            auto_start_cameras=auto_start_cameras,
        )

    if window_mode == "hidden":
        _hide_process_windows(exe_path)

    job_detached = bool(getattr(proc, "_vcli_job_detached", True))
    extra: dict[str, Any] = {}
    if not job_detached:
        extra["job_detached"] = False
        extra["job_lifetime_note"] = (
            "受父终端 Job Object 约束未能脱离，当前 shell 退出时宿主进程会被回收；"
            "如需在单命令内完成启动->多帧采样->抓图->停止请使用 host eval"
        )
    return {
        "started": True,
        "target": target,
        "pid": proc.pid,
        "exe": str(exe_path),
        "project": str(proj_path),
        "run": run,
        "window_mode": window_mode,
        "state": work_state,
        **({"cameras": cameras_started} if cameras_started else {}),
        **({"menu_start": menu_started} if menu_started else {}),
        **extra,
        **open_info,
    }


def stop_host(
    cfg: RuntimeConfig,
    *,
    target: str = "mvp",
    save: bool | None = None,
    force: bool = False,
    timeout: float = 8.0,
    expected_pid: int | None = None,
) -> dict[str, Any]:
    """Stop target process cleanly (supports hidden windows). Never edits any project XML."""
    exe_path, _cfg_path = target_paths(cfg, target)
    procs = running_processes(exe_path)
    if expected_pid is not None and [p.pid for p in procs] != [expected_pid]:
        raise ConflictError("宿主 PID 已变化，未发送关闭请求")
    if not procs:
        return {"stopped": True, "target": target, "already_stopped": True, "pids": []}

    pids = [p.pid for p in procs]
    if not force:
        _ensure_uipi_for_procs(exe_path, procs)
        for p in procs:
            if target == "console" and not getattr(sys, "frozen", False):
                # Attach in a child so the CLI never detaches its own console.
                helper = Path(__file__).with_name("_console_exit.py")
                result = subprocess.run(
                    [sys.executable, str(helper), str(p.pid)],
                    creationflags=subprocess.DETACHED_PROCESS, check=False,
                )
                if result.returncode == 0:
                    continue
            for hwnd, title, _cls, visible in top_windows(p.pid):
                if visible or title:
                    post_close(hwnd)

        handled: set[int] = set()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            alive = running_processes(exe_path)
            if not alive:
                return {"stopped": True, "target": target, "already_stopped": False, "pids": pids, "forced": False}
            for p in alive:
                for hwnd, title, _cls, visible in top_windows(p.pid):
                    if hwnd in handled or not (visible or title):
                        continue
                    texts = [title] + [t for _ch, t, _c in child_windows(hwnd) if t]
                    if any("保存" in t for t in texts):
                        if save is None:
                            raise ConflictError("退出时弹出“是否保存修改”对话框，请传 --save 或 --discard")
                        handled.add(hwnd)
                        label_targets = ("是", "yes") if save else ("否", "no")
                        _click_dialog_confirm(hwnd, label_targets, IDYES if save else IDNO)
            time.sleep(0.3)

        raise RuntimeFailure(f"等待 {timeout}s 后 {exe_path.name} 仍未退出（可确认后传 --force）")

    for p in running_processes(exe_path):
        try:
            p.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(running_processes(exe_path), timeout=3.0)
    for p in alive:
        try:
            p.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(alive, timeout=1.0)
    remaining = running_processes(exe_path)
    if remaining:
        rem_pids = [p.pid for p in remaining]
        if not is_admin():
            raise ElevationRequiredError(
                f"强制结束 {exe_path.name} (pid={rem_pids}) 权限不足，需要管理员权限"
            )
        raise RuntimeFailure(f"强制结束未完成，进程仍在运行: pid={rem_pids}")
    return {"stopped": True, "target": target, "already_stopped": False, "pids": pids, "forced": True}


_TCC_PRINT_RE = re.compile(r"^!\s+\d{2}-\d{2}-\d{2}-\d+\s+TCC:")
_BENIGN_LOG_MARKERS = (
    "有客户端退出!当前客户数:",
    "socket_accept返回错误!",
)
_SESSION_START_MARKERS = (
    "成功加载动态链接库文件:",
    "启动web服务成功",
    "OnStartWorking called",
)
# MVP WebApi logs every HTTP request as ``* HH-MM-SS-mmm   mvp/<endpoint>``.
# Routine polling endpoints dominate the log tail and are not useful alerts.
_ROUTINE_WEBAPI_RE = re.compile(
    r"^[!*]\s+\d{2}-\d{2}-\d{2}-\d+\s+mvp/"
    r"(?:get-attributes|get-components-list|get-component-info|get-component-image|set-attributes)\s*$"
)
MAX_LOG_TAIL_BYTES = 512 * 1024


def _is_benign_log_error(line: str) -> bool:
    if _TCC_PRINT_RE.match(line.lstrip()):
        return True
    return any(marker in line for marker in _BENIGN_LOG_MARKERS)


def _is_routine_request_log(line: str) -> bool:
    return bool(_ROUTINE_WEBAPI_RE.match(line.strip()))


def _is_filtered_noise(line: str) -> bool:
    return _is_benign_log_error(line) or _is_routine_request_log(line)


def _read_log_window(log_path: Path, *, since_bytes: int, max_tail_bytes: int | None = None) -> tuple[bytes, bool]:
    """Read from ``since_bytes`` or at most the last ``max_tail_bytes``.

    Tail reads discard a partial first line so callers never see a chopped
    timestamp/line.  Returns ``(raw, truncated_tail)``.
    """
    if max_tail_bytes is None:
        max_tail_bytes = MAX_LOG_TAIL_BYTES
    size = log_path.stat().st_size
    if since_bytes > 0:
        start = min(since_bytes, size)
        with log_path.open("rb") as handle:
            handle.seek(start)
            return handle.read(), False
    start = max(0, size - max(1, int(max_tail_bytes)))
    with log_path.open("rb") as handle:
        handle.seek(start)
        raw = handle.read()
    if start > 0:
        newline = raw.find(b"\n")
        raw = raw[newline + 1 :] if newline >= 0 else b""
    return raw, start > 0


def read_logs(
    cfg: RuntimeConfig,
    *,
    tail: int = 50,
    errors_only: bool = False,
    day: str | None = None,
    since_bytes: int = 0,
    since_last_session: bool = False,
    exclude_noise: bool = False,
) -> dict[str, Any]:
    date_str = day or datetime.datetime.now().strftime("%Y%m%d")
    log_path = cfg.log_dir / f"{date_str}.log"
    if not log_path.is_file():
        return {"path": str(log_path), "exists": False, "lines": [], "error_count": 0}
    raw, truncated_tail = _read_log_window(log_path, since_bytes=since_bytes)
    decoded = [ln for ln in raw.decode("gbk", errors="replace").splitlines() if ln.strip()]
    if since_last_session and since_bytes <= 0 and decoded:
        start_idx = 0
        for idx in range(len(decoded) - 1, -1, -1):
            if any(m in decoded[idx] for m in _SESSION_START_MARKERS):
                # Walk back slightly to include contiguous start lines from same second/DLL load block
                j = idx
                while j > 0 and any(m in decoded[j - 1] for m in _SESSION_START_MARKERS + ("Connected by client!", "输出图像-读取属性值")):
                    j -= 1
                start_idx = j
                break
        decoded = decoded[start_idx:]

    all_errors = [line for line in decoded if line.lstrip().startswith("!")]
    filtered_noise = 0
    filtered_error_noise = 0
    filtered_request_noise = 0
    if exclude_noise:
        error_lines = [ln for ln in all_errors if not _is_benign_log_error(ln)]
        filtered_error_noise = len(all_errors) - len(error_lines)
        body_lines = [ln for ln in decoded if not _is_filtered_noise(ln)]
        filtered_request_noise = sum(1 for ln in decoded if _is_routine_request_log(ln))
        filtered_noise = filtered_error_noise + filtered_request_noise
    else:
        error_lines = all_errors
        body_lines = decoded

    selected = error_lines[-tail:] if errors_only else body_lines[-tail:]
    out: dict[str, Any] = {
        "path": str(log_path),
        "exists": True,
        "total_lines": len(decoded),
        "error_count": len(error_lines),
        "lines": selected,
        "truncated_tail": truncated_tail,
    }
    if exclude_noise:
        out["filtered_noise_count"] = filtered_noise
        out["filtered_error_noise_count"] = filtered_error_noise
        out["filtered_request_noise_count"] = filtered_request_noise
    return out
