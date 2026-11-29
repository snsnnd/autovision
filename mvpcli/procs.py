# -*- coding: utf-8 -*-
"""三个软件的进程管理：查询、启动、优雅停止。

停止策略（AGENTS.md：强杀必须先经用户授权）：
  1. 默认给目标进程的所有可见窗口发 WM_CLOSE，让程序自己走正常退出流程；
  2. 超时仍未退出则如实报告，并提示需要 --force；
  3. 只有显式 --force 才 terminate/kill。
"""
from __future__ import annotations

import ctypes
import datetime
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

import psutil

from . import paths

WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WAIT_EXIT_S = 8.0
IDOK = 1
IDCANCEL = 2
IDYES = 6
IDNO = 7
ID_FILE_OPEN = 57601

_user32 = ctypes.windll.user32


def _norm(name: str) -> str:
    return (name or "").rsplit(".", 1)[0].lower()


def running(key: str) -> list[psutil.Process]:
    """返回该软件当前存活的进程列表（含同名子进程）。"""
    spec = paths.spec(key)
    want = {_norm(n) for n in spec["process"]}
    expected = None
    try:
        expected = os.path.normcase(str(paths.resolve_exe(key).resolve()))
    except (OSError, SystemExit):
        pass
    out = []
    for p in psutil.process_iter(["pid", "name", "exe", "create_time"]):
        try:
            if _norm(p.info.get("name")) not in want:
                continue
            actual = p.info.get("exe")
            if expected and actual:
                if os.path.normcase(str(Path(actual).resolve())) != expected:
                    continue
            out.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return out


def running_any() -> dict[str, list[psutil.Process]]:
    return {k: running(k) for k in paths.APPS}


def info(p: psutil.Process) -> dict:
    try:
        exe = p.exe()
    except (psutil.AccessDenied, psutil.NoSuchProcess):
        exe = ""
    try:
        cwd = p.cwd()
    except (psutil.AccessDenied, psutil.NoSuchProcess):
        cwd = ""
    try:
        mem = round(p.memory_info().rss / 1024 / 1024, 1)
    except (psutil.AccessDenied, psutil.NoSuchProcess):
        mem = None
    return {"pid": p.pid, "exe": exe, "cwd": cwd, "rss_mb": mem}


def start(key: str, args: list[str] | None = None, dry_run: bool = False) -> int:
    spec = paths.spec(key)
    exe = paths.require_exe(key)
    cwd = str(spec["cwd"])
    launcher = spec.get("launcher")
    if launcher and Path(launcher).exists():
        cmd = ["cmd", "/c", str(launcher), *(args or [])]
    else:
        if launcher:
            # 启动器随安装包分发，缺失时直接启动 exe（cwd=exe 目录，DLL 仍可解析）
            print("提示: 启动器缺失（%s），改为直接启动 %s" % (Path(launcher).name, exe.name))
        cmd = [str(exe), *(args or [])]

    already = running(key)
    if already and not dry_run:
        print("已在运行，未重复启动: pid=" + ",".join(str(p.pid) for p in already))
        return 3

    if dry_run:
        print("DRY-RUN cwd=%s cmd=%s" % (cwd, " ".join(cmd)))
        return 0

    try:
        proc = subprocess.Popen(cmd, cwd=cwd)
    except OSError as e:
        if getattr(e, "winerror", None) == 740:
            from . import elevate
            if not elevate.is_admin():
                print("%s 要求管理员权限，正在请求 UAC 后重试同一条命令 ..." % spec["label"])
                return elevate.relaunch(sys.argv[1:])
            print("已以管理员身份运行，但仍被拒绝启动: %s" % e)
        else:
            print("启动 %s 失败: %s" % (spec["label"], e))
        return 5
    time.sleep(0.3)
    print("已启动 %s(%s) pid=%s" % (spec["label"], key, proc.pid))
    if key == "mvp":
        print("提示: MVPlatform 启动后会先出登录框（协议 §10.1：WM_COMMAND 1 = 确定）。")
    if key == "qapp":
        print("提示: MVP_QApp.cfg 当前 AotuLoadProject=false，会弹工程选择框；"
              "用 `mvpcli cfg set qapp AotuLoadProject=true` 可改为自动加载。")
    return 0


def _visible_windows(pid: int) -> list[int]:
    """该进程的全部可见顶层窗口句柄。"""
    found: list[int] = []
    CMPFUNC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lparam):
        wpid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        if wpid.value == pid and _user32.IsWindowVisible(hwnd):
            found.append(int(hwnd))
        return True

    _user32.EnumWindows(CMPFUNC(cb), 0)
    return found


def _close_windows(pid: int) -> int:
    """给指定 pid 的所有可见顶层窗口发 WM_CLOSE，返回发送数量。"""
    found = _visible_windows(pid)
    for h in found:
        _user32.PostMessageW(h, WM_CLOSE, 0, 0)
    return len(found)


def dialog_buttons(hwnd: int) -> dict[str, int]:
    """对话框里的按钮：{去掉助记符的文本: 句柄}。"""
    out: dict[str, int] = {}
    for h, text, cls, _rect in child_windows(hwnd):
        if cls.lower() != "button":
            continue
        label = (text or "").replace("&", "").strip()
        if label:
            out[label] = h
    return out


def save_prompt(pid: int) -> tuple[int, str, dict[str, int]] | None:
    """找“是否保存当前工程的修改?”这类模态框，返回 (hwnd, 标题, 按钮表)。

    判据：窗口里有按钮，且窗口标题或任一子控件文本含“保存”。不猜句柄：
    只有真的读到“保存”字样才算，避免把登录框/文件框当成保存框。
    """
    for hwnd in _visible_windows(pid):
        buttons = dialog_buttons(hwnd)
        if not buttons:
            continue
        title = get_window_text(hwnd)
        texts = [title] + [t for _h, t, _c, _r in child_windows(hwnd) if t]
        if not any("保存" in t for t in texts):
            continue
        return hwnd, title, buttons
    return None


def _click_save_choice(hwnd: int, buttons: dict[str, int], save: bool) -> str:
    """点“是”(保存) 或“否”(放弃修改)；读不到按钮时回落到 IDYES/IDNO。"""
    heads = ("是", "yes") if save else ("否", "no")
    for label, h in buttons.items():
        low = label.lower()
        if any(low.startswith(k) for k in heads):
            if click_button(h):
                return label
    fallback = dlg_item(hwnd, IDYES if save else IDNO)
    if fallback and click_button(fallback):
        return "是(IDYES)" if save else "否(IDNO)"
    return "未找到“%s”按钮" % ("是" if save else "否")


def stop(key: str, force: bool = False, timeout: float = WAIT_EXIT_S,
         save: bool | None = None) -> int:
    """优雅停止。

    save: None = 遇到“是否保存修改?”就立刻放弃等待并提示（返回 3），
          True = 点“是”保存后退出，False = 点“否”放弃修改后退出。
    """
    spec = paths.spec(key)
    procs = running(key)
    if not procs:
        print("%s 未在运行" % spec["label"])
        return 0

    if force:
        for p in procs:
            try:
                p.terminate()
            except psutil.Error:
                pass
        _gone, alive = psutil.wait_procs(procs, timeout=timeout)
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
        # kill() 只表示发出了终止请求，不能据此宣称工程已释放。
        # 重新枚举目标进程，覆盖拒绝结束、权限不足和进程竞态。
        psutil.wait_procs(alive, timeout=1.0)
        remaining = running(key)
        if remaining:
            pids = [p.pid for p in remaining]
            print("强制结束未完成：%s 仍在运行 pid=%s" %
                  (spec["label"], pids), file=sys.stderr)
            return 5
        print("已强制结束 %s（%d 个进程）" % (spec["label"], len(procs)))
        return 0

    for p in procs:
        try:
            n = _close_windows(p.pid)
            print("  pid=%d 已发送 WM_CLOSE（窗口 %d 个）" % (p.pid, n))
        except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
            print("  pid=%d 无法发送关闭消息: %s" % (p.pid, e))

    handled: set[int] = set()
    deadline = time.time() + timeout
    while time.time() < deadline:
        live = running(key)
        if not live:
            print("%s 已正常退出" % spec["label"])
            return 0
        prompt = None
        for p in live:
            try:
                found = save_prompt(p.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                found = None
            if found and found[0] not in handled:
                prompt = found
                break
        if prompt:
            hwnd, title, buttons = prompt
            if save is None:
                print("检测到退出确认框: %s" % (title or "(无标题)"))
                print("  按钮: %s" % (", ".join(buttons) or "(未读到文本)"))
                print("  已中止等待（不再耗到超时）。用 --save 保存并退出，"
                      "--discard 放弃修改退出。")
                return 3
            handled.add(hwnd)
            label = _click_save_choice(hwnd, buttons, save)
            print("  退出确认框: %s -> 点“%s”（%s）"
                  % (title or "(无标题)", label, "保存" if save else "放弃修改"))
        time.sleep(0.3)

    left = [p.pid for p in running(key)]
    print("超时：%s 仍在运行 pid=%s" % (spec["label"], left))
    if key == "qapp":
        print("  MVP_QApp 退出时可能弹保存提示，需人工确认（可加 --discard）。")
    if key == "virpcp":
        print("  VirQt 退出会问是否保存配置：想保留磁盘 flash 原样请选 No（--discard）。")
    print("  如需强杀请显式加 --force（AGENTS.md：强杀须用户授权）。")
    return 2


def status(key: str) -> dict:
    spec = paths.spec(key)
    procs = running(key)
    exe = paths.resolve_exe(key)
    d = {
        "app": key,
        "label": spec["label"],
        "running": bool(procs),
        "pids": [p.pid for p in procs],
        "exe": str(exe),
        "exe_exists": exe.exists(),
        "cfg": str(spec["cfg"]) if spec.get("cfg") else None,
    }
    if procs:
        try:
            d.update(info(procs[0]))
        except psutil.Error:
            pass
    return d


# ---------------------------------------------------------------- 启动闭环校验
_CRASH_WORDS = ("minidump", "出了点小问题", "程序错误", "unhandled exception")


def main_window(key: str) -> int | None:
    """该程序最大的可见顶层窗口（用于判断是否最小化/在屏幕外）。"""
    targets = {p.pid for p in running(key)}
    if not targets:
        return None
    best, best_area = None, -1

    def cb(hwnd, _lp):
        nonlocal best, best_area
        wpid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        if wpid.value in targets and _user32.IsWindowVisible(hwnd):
            r = wintypes.RECT()
            _user32.GetWindowRect(hwnd, ctypes.byref(r))
            area = (r.right - r.left) * (r.bottom - r.top)
            if area > best_area:
                best_area, best = area, int(hwnd)
        return True

    _user32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(cb), 0)
    return best


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = wintypes.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def is_iconic(hwnd: int) -> bool:
    return bool(_user32.IsIconic(hwnd))


def is_offscreen(rect: tuple[int, int, int, int]) -> bool:
    """窗口是否被放在可见桌面之外。

    实测坐标不止 -32000：MVPlatform 也会落在 (-21333,-21333)，所以不能只认
    “<= -30000”，否则会把隐藏窗口当成正常窗口继续截图（必然失败）。
    """
    left, top, right, bottom = rect
    if right <= 0 or bottom <= 0:
        return True
    return left < -5000 or top < -5000


def bring_on_screen(key: str, width: int = 1280, height: int = 800) -> dict | None:
    """把该程序主窗口挪回屏幕内。返回 {hwnd, moved, from, to}。"""
    hwnd = main_window(key)
    if hwnd is None:
        return None
    rect = window_rect(hwnd)
    left, top, right, bottom = rect
    if not is_offscreen(rect) and not is_iconic(hwnd):
        return {"hwnd": hwnd, "moved": False, "from": rect, "to": rect}
    _user32.ShowWindow(hwnd, 9)                     # SW_RESTORE
    time.sleep(0.2)
    w = width if right <= left else max(400, min(right - left, 2560))
    h = height if bottom <= top else max(300, min(bottom - top, 1440))
    SWP_SHOWWINDOW = 0x0040
    ok = bool(_user32.SetWindowPos(hwnd, 0, 40, 40, w, h, SWP_SHOWWINDOW))
    time.sleep(0.3)
    return {"hwnd": hwnd, "moved": ok, "from": rect, "to": window_rect(hwnd)}


_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, wintypes.UINT]


def child_windows(hwnd: int) -> list[tuple[int, str, str, tuple[int, int, int, int]]]:
    """子窗口清单：(hwnd, 文本, 类名, (left, top, right, bottom))。"""
    out: list[tuple[int, str, str, tuple[int, int, int, int]]] = []
    CMPFUNC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _lp):
        n = _user32.GetWindowTextLengthW(h)
        buf = ctypes.create_unicode_buffer(n + 1)
        _user32.GetWindowTextW(h, buf, n + 1)
        cls = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(h, cls, 256)
        r = wintypes.RECT()
        _user32.GetWindowRect(h, ctypes.byref(r))
        out.append((int(h), buf.value, cls.value, (r.left, r.top, r.right, r.bottom)))
        return True

    _user32.EnumChildWindows(hwnd, CMPFUNC(cb), 0)
    return out


def real_click(hwnd: int, rx: float, ry: float) -> tuple[int, int] | None:
    """按客户区相对坐标做一次真实鼠标点击。"""
    r = wintypes.RECT()
    if not _user32.GetClientRect(hwnd, ctypes.byref(r)):
        return None
    return real_click_px(hwnd, int((r.right - r.left) * rx), int((r.bottom - r.top) * ry))


def real_click_px(hwnd: int, x: int, y: int) -> tuple[int, int] | None:
    """在客户区像素坐标处做一次真实鼠标点击（移动光标 + 按下 + 抬起）。

    MFC/CMFCToolBar 只认真实输入：PostMessage 的 WM_LBUTTONDOWN/UP 不会触发
    按钮（实测点了没反应）。必须在管理员进程里调用（UIPI）；`mvp run` 会自动
    经计划任务提权，满足条件。
    """
    pt = wintypes.POINT(x, y)
    if not _user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    old = wintypes.POINT()
    _user32.GetCursorPos(ctypes.byref(old))
    root = _user32.GetAncestor(hwnd, 2)      # GA_ROOT
    _user32.SetForegroundWindow(root or hwnd)
    time.sleep(0.15)
    _user32.SetCursorPos(pt.x, pt.y)
    time.sleep(0.08)
    _user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
    time.sleep(0.05)
    _user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
    time.sleep(0.12)
    _user32.SetCursorPos(old.x, old.y)
    return pt.x, pt.y


def real_click_screen(x: int, y: int, hwnd: int | None = None) -> tuple[int, int]:
    """按屏幕绝对坐标做一次真实鼠标点击（可先激活 hwnd 所在顶层窗口）。"""
    if hwnd:
        root = _user32.GetAncestor(hwnd, 2)
        _user32.SetForegroundWindow(root or hwnd)
        time.sleep(0.15)
    old = wintypes.POINT()
    _user32.GetCursorPos(ctypes.byref(old))
    _user32.SetCursorPos(x, y)
    time.sleep(0.08)
    _user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
    time.sleep(0.05)
    _user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
    time.sleep(0.12)
    _user32.SetCursorPos(old.x, old.y)
    return x, y


# ---------------------------------------------------------------- 顶层窗口 / 消息
def top_windows(pid: int) -> list[tuple[int, str, str]]:
    """该进程的全部顶层窗口：(hwnd, 标题, 类名)。"""
    out: list[tuple[int, str, str]] = []
    CMPFUNC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _lp):
        wpid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(h, ctypes.byref(wpid))
        if wpid.value == pid:
            n = _user32.GetWindowTextLengthW(h)
            buf = ctypes.create_unicode_buffer(n + 1)
            _user32.GetWindowTextW(h, buf, n + 1)
            cls = ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(h, cls, 256)
            out.append((int(h), buf.value, cls.value))
        return True

    _user32.EnumWindows(CMPFUNC(cb), 0)
    return out


def find_window(key: str, needle: str, exact: bool = False) -> int | None:
    """按标题找该程序（任一进程）的顶层窗口。"""
    for p in running(key):
        for h, title, _cls in top_windows(p.pid):
            if (title == needle) if exact else (needle in title):
                return h
    return None


def send_command(hwnd: int, cmd: int, timeout_ms: int = 3000) -> bool:
    """给窗口发 WM_COMMAND（同步等待），返回是否送达。"""
    r = ctypes.c_size_t()
    ok = _user32.SendMessageTimeoutW(hwnd, WM_COMMAND, cmd, 0, 0x0002,
                                     timeout_ms, ctypes.byref(r))
    return bool(ok)


def set_window_text(hwnd: int, text: str) -> bool:
    buf = ctypes.create_unicode_buffer(text)
    result = ctypes.c_size_t()
    sent = _user32.SendMessageTimeoutW(wintypes.HWND(hwnd), 0x000C, 0,
                                       wintypes.LPARAM(ctypes.addressof(buf)), 0x0002, 2000,
                                       ctypes.byref(result))
    return bool(sent and result.value)


BM_CLICK = 0x00F5


def click_button(hwnd: int) -> bool:
    """给按钮发 BM_CLICK（对话框按钮最可靠的方式）。"""
    return bool(_user32.SendMessageW(hwnd, BM_CLICK, 0, 0))


def dlg_item(hwnd: int, control_id: int) -> int | None:
    h = _user32.GetDlgItem(hwnd, control_id)
    return int(h) if h else None


def is_window_visible(hwnd: int) -> bool:
    return bool(_user32.IsWindowVisible(hwnd))


def ctrl_id(hwnd: int) -> int:
    return int(_user32.GetDlgCtrlID(hwnd))


LB_GETCOUNT = 0x018B
LB_GETTEXT = 0x0189
LB_GETTEXTLEN = 0x018A
LB_SETCURSEL = 0x0186
LB_GETCURSEL = 0x0188


def listbox_items(hwnd: int, limit: int = 500) -> list[str]:
    """读取 ListBox 全部文本（需要管理员：字符串缓冲区要建在目标进程里）。"""
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = _k32.OpenProcess(_PROCESS_VM, False, pid.value)
    if not h:
        return []
    buf = _k32.VirtualAllocEx(h, None, 4096, _MEM_COMMIT_RESERVE, _PAGE_RW)
    if not buf:
        _k32.CloseHandle(h)
        return []
    got = ctypes.c_size_t()
    out: list[str] = []
    try:
        n = int(_user32.SendMessageW(hwnd, LB_GETCOUNT, 0, 0))
        for i in range(max(0, min(n, limit))):
            ln = int(_user32.SendMessageW(hwnd, LB_GETTEXTLEN, i, 0))
            if ln <= 0:
                out.append("")
                continue
            _user32.SendMessageW(hwnd, LB_GETTEXT, i, buf)
            raw = ctypes.create_string_buffer(1024)
            _k32.ReadProcessMemory(h, buf, raw, 1024, ctypes.byref(got))
            data = raw.raw
            out.append(data.decode("gbk", errors="replace").split("\x00")[0]
                       or data.decode("utf-16-le", errors="replace").split("\x00")[0])
    finally:
        _k32.VirtualFreeEx(h, buf, 0, _MEM_RELEASE)
        _k32.CloseHandle(h)
    return out


def listbox_select(hwnd: int, index: int) -> bool:
    return bool(_user32.SendMessageW(hwnd, LB_SETCURSEL, index, 0))


def listbox_count(hwnd: int) -> int:
    return int(_user32.SendMessageW(hwnd, LB_GETCOUNT, 0, 0))


def listbox_cursel(hwnd: int) -> int:
    return int(_user32.SendMessageW(hwnd, LB_GETCURSEL, 0, 0))


LB_GETITEMHEIGHT = 0x01A1


def listbox_item_point(hwnd: int, index: int) -> tuple[int, int] | None:
    """第 index 项在客户区里的可点击中心坐标（用于真实点击选中）。"""
    ih = int(_user32.SendMessageW(hwnd, LB_GETITEMHEIGHT, 0, 0))
    if ih <= 0:
        return None
    r = wintypes.RECT()
    if not _user32.GetClientRect(hwnd, ctypes.byref(r)):
        return None
    return max(4, r.right // 2), index * ih + ih // 2


def get_window_text(hwnd: int) -> str:
    # GetWindowTextW cannot read edit controls owned by another process.
    buf = ctypes.create_unicode_buffer(32768)
    result = ctypes.c_size_t()
    sent = _user32.SendMessageTimeoutW(wintypes.HWND(hwnd), 0x000D, len(buf),
                                       wintypes.LPARAM(ctypes.addressof(buf)), 0x0002, 2000,
                                       ctypes.byref(result))
    return buf.value if sent else ""


def send_key(hwnd: int, vk: int) -> None:
    """给控件发一次 WM_KEYDOWN + WM_KEYUP（列表控件靠它移动选中项并通知父窗）。"""
    _user32.SendMessageW(hwnd, 0x0100, vk, 0)
    _user32.SendMessageW(hwnd, 0x0101, vk, 0)


WM_CHAR = 0x0102


def type_text(hwnd: int, text: str) -> None:
    """逐字符输入（WM_CHAR），用于 WM_SETTEXT 不生效的编辑框。"""
    for ch in text:
        _user32.SendMessageW(hwnd, WM_CHAR, ord(ch), 1)


def send_command_wparam(hwnd: int, wparam: int) -> bool:
    """发 WM_COMMAND 并自定义 wParam（用于模拟列表选择通知）。"""
    r = ctypes.c_size_t()
    return bool(_user32.SendMessageTimeoutW(hwnd, 0x0111, wparam, 0, 0x0002, 2000,
                                            ctypes.byref(r)))


# ---------------------------------------------------------------- 截图像素定位
class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


_gdi = ctypes.windll.gdi32
_gdi.CreateCompatibleDC.restype = wintypes.HDC
_gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
_gdi.CreateCompatibleBitmap.restype = wintypes.HBITMAP
_gdi.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
_gdi.SelectObject.restype = wintypes.HGDIOBJ
_gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_gdi.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                           ctypes.c_void_p, ctypes.POINTER(_BITMAPINFO), wintypes.UINT]
_gdi.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi.DeleteDC.argtypes = [wintypes.HDC]
_user32.GetWindowDC.restype = wintypes.HDC
_user32.GetWindowDC.argtypes = [wintypes.HWND]
_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
_user32.PrintWindow.restype = wintypes.BOOL
_user32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetDlgItem.restype = wintypes.HWND
_user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
_user32.SetWindowTextW.restype = wintypes.BOOL
_user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                        wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                                        ctypes.POINTER(ctypes.c_size_t)]
_user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t


def grab_window(hwnd: int) -> dict | None:
    """PrintWindow 抓窗口像素（BGRX），返回 {w,h,left,top,buf}；失败返回 None。"""
    r = wintypes.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    if w <= 0 or h <= 0:
        return None
    hdc = _user32.GetWindowDC(hwnd)
    if not hdc:
        return None
    mdc = _gdi.CreateCompatibleDC(hdc)
    bmp = _gdi.CreateCompatibleBitmap(hdc, w, h)
    old = _gdi.SelectObject(mdc, bmp)
    ok = _user32.PrintWindow(hwnd, mdc, 2)
    bi = _BITMAPINFO()
    bi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bi.bmiHeader.biWidth = w
    bi.bmiHeader.biHeight = -h
    bi.bmiHeader.biPlanes = 1
    bi.bmiHeader.biBitCount = 32
    buf = ctypes.create_string_buffer(w * h * 4)
    got = _gdi.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    _gdi.SelectObject(mdc, old)
    _gdi.DeleteObject(bmp)
    _gdi.DeleteDC(mdc)
    _user32.ReleaseDC(hwnd, hdc)
    if not ok or got != h:
        return None
    return {"w": w, "h": h, "left": r.left, "top": r.top, "buf": buf.raw}


def find_green_click(img: dict, box: tuple[int, int, int, int]) -> tuple[int, int] | None:
    """在 box 内找最大的绿色像素簇（启动按钮的绿色三角），返回图像坐标中心。"""
    w, h, buf = img["w"], img["h"], img["buf"]
    x1, y1, x2, y2 = box
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    cols: dict[int, list[int]] = {}
    for y in range(y1, y2):
        base = y * w * 4
        for x in range(x1, x2):
            i = base + x * 4
            b, g, r = buf[i], buf[i + 1], buf[i + 2]
            if g > 90 and g > r + 40 and g > b + 40:
                cols.setdefault(x, []).append(y)
    if not cols:
        return None
    xs = sorted(cols)
    clusters, cur = [], [xs[0]]
    for x in xs[1:]:
        if x - cur[-1] <= 2:
            cur.append(x)
        else:
            clusters.append(cur)
            cur = [x]
    clusters.append(cur)
    best = max(clusters, key=lambda c: sum(len(cols[x]) for x in c))
    pts = [(x, y) for x in best for y in cols[x]]
    return (sum(p[0] for p in pts) // len(pts), sum(p[1] for p in pts) // len(pts))


# ---------------------------------------------------------------- 工具栏按钮定位
TB_BUTTONCOUNT = 0x0418
TB_GETBUTTON = 0x0417
TB_GETITEMRECT = 0x041D
TB_GETBUTTONTEXTW = 0x044B
TB_GETBUTTONTEXTA = 0x042D
TBSTYLE_SEP = 0x01
TBSTATE_ENABLED = 0x04
_PROCESS_VM = 0x0008 | 0x0010 | 0x0020 | 0x0400   # OPERATION|READ|WRITE|QUERY_INFORMATION
_MEM_COMMIT_RESERVE = 0x1000 | 0x2000
_MEM_RELEASE = 0x8000
_PAGE_RW = 0x04


class _TBBUTTON(ctypes.Structure):
    """x64 布局：4+4+1+1+6 字节后跟两个 8 字节字段，共 32 字节。"""
    _fields_ = [("iBitmap", ctypes.c_int), ("idCommand", ctypes.c_int),
                ("fsState", ctypes.c_ubyte), ("fsStyle", ctypes.c_ubyte),
                ("bReserved", ctypes.c_ubyte * 6),
                ("dwData", ctypes.c_size_t), ("iString", ctypes.c_size_t)]


_k32 = ctypes.windll.kernel32
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32.VirtualAllocEx.restype = ctypes.c_void_p
_k32.VirtualAllocEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t,
                                wintypes.DWORD, wintypes.DWORD]
_k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                   ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
_k32.VirtualFreeEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.SendMessageW.restype = ctypes.c_ssize_t


def toolbar_buttons(tool_hwnd: int) -> list[dict]:
    """枚举工具栏按钮：id / 文本 / 客户区矩形 / 是否可用。

    需要管理员权限（要在目标进程里申请一块缓冲区放 TBBUTTON/RECT）。
    """
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(tool_hwnd, ctypes.byref(pid))
    h = _k32.OpenProcess(_PROCESS_VM, False, pid.value)
    if not h:
        return []
    buf = _k32.VirtualAllocEx(h, None, 4096, _MEM_COMMIT_RESERVE, _PAGE_RW)
    if not buf:
        _k32.CloseHandle(h)
        return []
    got = ctypes.c_size_t()
    out: list[dict] = []
    try:
        count = int(_user32.SendMessageW(tool_hwnd, TB_BUTTONCOUNT, 0, 0))
        for i in range(max(0, count)):
            tb = _TBBUTTON()
            _user32.SendMessageW(tool_hwnd, TB_GETBUTTON, i, buf)
            if not _k32.ReadProcessMemory(h, buf, ctypes.byref(tb),
                                          ctypes.sizeof(tb), ctypes.byref(got)):
                continue
            if tb.fsStyle & TBSTYLE_SEP:
                continue
            text = ""
            if tb.idCommand:
                for msg, enc in ((TB_GETBUTTONTEXTW, "utf-16-le"),
                                 (TB_GETBUTTONTEXTA, "gbk")):
                    n = int(_user32.SendMessageW(tool_hwnd, msg, tb.idCommand, buf))
                    if n <= 0:
                        continue
                    raw = ctypes.create_string_buffer(512)
                    _k32.ReadProcessMemory(h, buf, raw, 512, ctypes.byref(got))
                    text = raw.raw.decode(enc, errors="replace").split("\x00")[0]
                    if text:
                        break
            rect = wintypes.RECT()
            if _user32.SendMessageW(tool_hwnd, TB_GETITEMRECT, i, buf):
                _k32.ReadProcessMemory(h, buf, ctypes.byref(rect),
                                       ctypes.sizeof(rect), ctypes.byref(got))
            out.append({"index": i, "id": tb.idCommand, "text": text,
                        "rect": (rect.left, rect.top, rect.right, rect.bottom),
                        "enabled": bool(tb.fsState & TBSTATE_ENABLED)})
    finally:
        _k32.VirtualFreeEx(h, buf, 0, _MEM_RELEASE)
        _k32.CloseHandle(h)
    return out


def find_toolbar_button(tool_hwnd: int, names: tuple[str, ...]) -> dict | None:
    try:
        buttons = toolbar_buttons(tool_hwnd)
    except Exception:      # 非管理员/控件不支持时安静回退
        return None
    for b in buttons:
        text = (b.get("text") or "").replace("&", "").strip()
        if text and any(n in text for n in names):
            return b
    return None


_user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
_user32.GetAncestor.restype = wintypes.HWND
_user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
_user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
_user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                wintypes.DWORD, ctypes.c_size_t]


def titles_of(pid: int) -> list[str]:
    out: list[str] = []

    def cb(hwnd, _lp):
        wpid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        if wpid.value == pid and _user32.IsWindowVisible(hwnd):
            n = _user32.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                _user32.GetWindowTextW(hwnd, buf, n + 1)
                if buf.value:
                    out.append(buf.value)
        return True

    _user32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(cb), 0)
    return out


def log_size() -> int:
    """当天日志文件的字节数（不存在算 0），用于比对启动后是否新增内容。"""
    p = paths.LOG_DIR / (datetime.datetime.now().strftime("%Y%m%d") + ".log")
    try:
        return p.stat().st_size
    except OSError:
        return 0


def crash_dialogs(procs_list: list[psutil.Process]) -> list[str]:
    out = []
    for p in procs_list:
        try:
            for t in titles_of(p.pid):
                if any(w in t.lower() for w in _CRASH_WORDS):
                    out.append(t)
        except psutil.Error:
            continue
    return out


def verify_start(key: str, project: str | None = None, timeout: float = 6.0,
                 log_before: int = 0) -> tuple[str, dict]:
    """启动后闭环校验：返回 (loaded|running|failed|crashed|no_window, 详情)。

    窗口/崩溃框是在启动过程中逐步出现的，这里轮询到超时，而不是只看第一眼。
    """
    stem = Path(project).stem.lower() if project else ""
    deadline = time.time() + timeout
    detail: dict = {}
    while True:
        procs_now = running(key)
        if not procs_now:
            if time.time() >= deadline:
                return "failed", {"reason": "进程未存活（启动后 %.0f 秒内退出）" % timeout}
            time.sleep(0.3)
            continue
        titles: list[str] = []
        for p in procs_now:
            try:
                titles += titles_of(p.pid)
            except psutil.Error:
                continue
        dialogs = crash_dialogs(procs_now)
        detail = {"pids": [p.pid for p in procs_now], "titles": titles,
                  "crash_dialogs": dialogs, "log_delta": log_size() - log_before}
        if dialogs:
            return "crashed", detail
        if stem and any(stem in t.lower() for t in titles):
            return "loaded", detail
        if time.time() >= deadline:
            return ("running" if titles else "no_window"), detail
        time.sleep(0.4)
