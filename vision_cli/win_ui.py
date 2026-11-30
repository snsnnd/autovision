"""Lazy-imported Windows process, cfg, log, and background UI helpers for MVPlatform."""

from __future__ import annotations

import ctypes
import datetime
import os
import re
import subprocess
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

import psutil

from .config import RuntimeConfig
from .errors import ConflictError, RuntimeFailure, UsageError
from . import host_client as hc
from . import xml_store as xs

WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
IDOK = 1
IDYES = 6
IDNO = 7
ID_FILE_OPEN = 57601

SW_HIDE = 0
SW_SHOWMINNOACTIVE = 7
STARTF_USESHOWWINDOW = 0x00000001

_CFG_ENCODINGS = ("utf-8-sig", "utf-8", "gbk")


def _user32():
    return ctypes.windll.user32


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
            title_buf = ctypes.create_unicode_buffer(512)
            cls_buf = ctypes.create_unicode_buffer(256)
            u32.GetWindowTextW(hwnd, title_buf, 512)
            u32.GetClassNameW(hwnd, cls_buf, 256)
            rows.append((int(hwnd), title_buf.value, cls_buf.value, bool(u32.IsWindowVisible(hwnd))))
        return True

    u32.EnumWindows(cb_type(cb), 0)
    return rows


def child_windows(hwnd: int) -> list[tuple[int, str, str]]:
    u32 = _user32()
    rows: list[tuple[int, str, str]] = []
    cb_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(child, _lp):
        title_buf = ctypes.create_unicode_buffer(512)
        cls_buf = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(child, title_buf, 512)
        u32.GetClassNameW(child, cls_buf, 256)
        rows.append((int(child), title_buf.value, cls_buf.value))
        return True

    u32.EnumChildWindows(hwnd, cb_type(cb), 0)
    return rows


def send_command(hwnd: int, cmd_id: int) -> None:
    _user32().PostMessageW(hwnd, WM_COMMAND, cmd_id, 0)


def read_cfg(cfg_path: Path) -> tuple[str, str]:
    if not cfg_path.is_file():
        raise UsageError(f"配置文件不存在: {cfg_path}")
    raw = cfg_path.read_bytes()
    for enc in _CFG_ENCODINGS:
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    raise RuntimeFailure(f"无法按 utf-8/gbk 解码配置文件: {cfg_path}")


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
                updated = val_pat.sub(lambda mm: f"{mm.group(1)}{mm.group(2)}<Val>{val}</Val>{mm.group(4)}", updated, count=1)
                changes.append({"key": key, "old": old, "new": val})
            continue
        m_flat = flat_pat.search(updated)
        if m_flat:
            old = m_flat.group(1) or ""
            if old != val:
                updated = flat_pat.sub(lambda _mm: f"<{key}>{val}</{key}>", updated, count=1)
                changes.append({"key": key, "old": old, "new": val})
            continue
        raise UsageError(f"配置项不存在: {key}")

    if updated == text:
        return {"applied": False, "unchanged": True, "changes": [], "path": str(cfg_path)}
    if not apply:
        return {"applied": False, "unchanged": False, "changes": changes, "path": str(cfg_path)}

    if running_processes(exe_path):
        raise ConflictError(f"{exe_path.name} 正在运行，写 cfg 前请先关闭")
    backup_dir, _fp = xs.backup_file(cfg_path, cfg.backup_dir, cfg_path.stem)
    xs.atomic_write_bytes(cfg_path, updated.encode(enc))
    return {
        "applied": True,
        "unchanged": False,
        "changes": changes,
        "path": str(cfg_path),
        "backup_dir": str(backup_dir),
    }


def _wait_window(exe_path: Path, needle: str, timeout: float) -> int | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for proc in running_processes(exe_path):
            for hwnd, title, _cls, visible in top_windows(proc.pid):
                if visible and needle in title:
                    return hwnd
        time.sleep(0.3)
    return None


def _wait_open_dialog(exe_path: Path, timeout: float) -> int | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for proc in running_processes(exe_path):
            for hwnd, _title, cls, visible in top_windows(proc.pid):
                if visible and cls == "#32770":
                    return hwnd
        time.sleep(0.3)
    return None


def _set_dialog_edit_and_submit(dlg_hwnd: int, project_path: Path) -> None:
    u32 = _user32()
    WM_SETTEXT = 0x000C
    edits = [h for h, _t, cls in child_windows(dlg_hwnd) if cls.lower() == "edit"]
    if not edits:
        raise RuntimeFailure("未能在打开工程对话框中找到文件路径输入框")
    u32.SendMessageW(edits[-1], WM_SETTEXT, 0, str(project_path))
    time.sleep(0.15)
    send_command(dlg_hwnd, IDOK)


def _popen_host(exe_path: Path, cwd: Path, window_mode: str) -> subprocess.Popen[bytes]:
    startupinfo = subprocess.STARTUPINFO()
    if window_mode in ("minimized", "hidden"):
        # Start minimized without activating so the desktop/terminal keeps focus.
        startupinfo.dwFlags |= STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = SW_SHOWMINNOACTIVE
    creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen(
        [str(exe_path)],
        cwd=str(cwd),
        startupinfo=startupinfo,
        creationflags=creationflags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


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

    if dry_run:
        return {
            "dry_run": True,
            "target": target,
            "exe": str(exe_path),
            "project": str(proj_path) if proj_path else None,
            "run": run,
            "window_mode": window_mode,
            "ensure_webapi": ensure_webapi,
            "webapi_port": webapi_port,
        }

    if running_processes(exe_path):
        raise ConflictError(f"{exe_path.name} 已在运行，请先执行 host stop")

    if ensure_webapi and proj_path is not None:
        from . import catalog

        tpl = catalog.find_webapi_template(cfg)
        if tpl is None:
            raise RuntimeFailure("未找到可用的 WebApi服务 模板工程")
        doc = xs.ProjectDocument.open(proj_path)
        doc.ensure_webapi(tpl, port=webapi_port or hc.DEFAULT_PORT)
        doc.commit(apply=True, backup_root=cfg.backup_dir, strict=True)

    if target == "console" and proj_path is not None:
        cfg_set(cfg, [("StartProject", proj_path.stem)], apply=True, target="console")
    elif target == "mvp" and cfg_path.is_file():
        cur_cfg = cfg_values(cfg_path)
        if cur_cfg.get("StartProject"):
            cfg_set(cfg, [("StartProject", "")], apply=True, target="mvp")

    try:
        proc = _popen_host(exe_path, cfg.bin_dir, window_mode)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 740:
            raise RuntimeFailure(f"启动 {exe_path.name} 需要管理员权限 (WinError 740)，请在提权终端下执行") from exc
        raise RuntimeFailure(f"启动 {exe_path.name} 失败: {exc}") from exc

    if proj_path is None:
        if window_mode == "hidden":
            time.sleep(1.0)
            _hide_process_windows(exe_path)
        return {"started": True, "target": target, "pid": proc.pid, "exe": str(exe_path), "window_mode": window_mode}

    if target == "mvp":
        login = _wait_window(exe_path, "登录", 25.0)
        if login:
            send_command(login, IDOK)

        main_hwnd = _wait_window(exe_path, "MVPlatform", 25.0)
        if not main_hwnd:
            raise RuntimeFailure("未等到 MVPlatform 主窗口出现")
        time.sleep(1.5)

        send_command(main_hwnd, ID_FILE_OPEN)
        dlg = _wait_open_dialog(exe_path, 15.0)
        if not dlg:
            raise RuntimeFailure("未能打开 MVPlatform 文件选择对话框")
        _set_dialog_edit_and_submit(dlg, proj_path)

        deadline = time.monotonic() + 40.0
        loaded = False
        while time.monotonic() < deadline:
            for p in running_processes(exe_path):
                for _h, title, _cls, _vis in top_windows(p.pid):
                    if " - " in title:
                        suffix = title.split(" - ", 1)[1].strip().casefold()
                        if suffix in {proj_path.name.casefold(), proj_path.stem.casefold()}:
                            loaded = True
                            break
            if loaded:
                break
            time.sleep(0.4)
        if not loaded:
            raise RuntimeFailure(f"40 秒内主窗口未显示工程 {proj_path.stem}")

    work_state = None
    if run:
        base = hc.discover_base(exe_path, port=webapi_port, timeout=2.0)
        hc.set_attributes_verified(base, [("组件管理器.启停开关", "true")])
        deadline_run = time.monotonic() + 8.0
        while time.monotonic() < deadline_run:
            vals = hc.get_attributes(base, ["组件管理器.工作状态"])
            work_state = vals.get("组件管理器.工作状态")
            if work_state == "正在运行":
                break
            time.sleep(0.25)
        if work_state != "正在运行":
            raise RuntimeFailure(f"工程启动后未进入正在运行状态: {work_state!r}")

    if window_mode == "hidden":
        _hide_process_windows(exe_path)

    return {
        "started": True,
        "target": target,
        "pid": proc.pid,
        "exe": str(exe_path),
        "project": str(proj_path),
        "run": run,
        "window_mode": window_mode,
        "state": work_state,
    }


def stop_host(
    cfg: RuntimeConfig,
    *,
    target: str = "mvp",
    save: bool | None = None,
    force: bool = False,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Stop target process cleanly (supports hidden windows). Never edits any project XML."""
    exe_path, _cfg_path = target_paths(cfg, target)
    procs = running_processes(exe_path)
    if not procs:
        return {"stopped": True, "target": target, "already_stopped": True, "pids": []}

    pids = [p.pid for p in procs]
    u32 = _user32()
    for p in procs:
        for hwnd, title, _cls, visible in top_windows(p.pid):
            if visible or title:
                u32.PostMessageW(hwnd, WM_CLOSE, 0, 0)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = running_processes(exe_path)
        if not alive:
            return {"stopped": True, "target": target, "already_stopped": False, "pids": pids, "forced": False}
        for p in alive:
            for hwnd, title, _cls, visible in top_windows(p.pid):
                if not (visible or title):
                    continue
                texts = [title] + [t for _ch, t, _c in child_windows(hwnd) if t]
                if any("保存" in t for t in texts):
                    if save is None:
                        raise ConflictError("退出时弹出“是否保存修改”对话框，请传 --save 或 --discard")
                    send_command(hwnd, IDYES if save else IDNO)
        time.sleep(0.3)

    if not force:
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
    return {"stopped": True, "target": target, "already_stopped": False, "pids": pids, "forced": True}


def read_logs(cfg: RuntimeConfig, *, tail: int = 50, errors_only: bool = False, day: str | None = None) -> dict[str, Any]:
    date_str = day or datetime.datetime.now().strftime("%Y%m%d")
    log_path = cfg.log_dir / f"{date_str}.log"
    if not log_path.is_file():
        return {"path": str(log_path), "exists": False, "lines": [], "error_count": 0}
    raw = log_path.read_bytes()
    decoded = raw.decode("gbk", errors="replace").splitlines()
    error_lines = [line for line in decoded if line.lstrip().startswith("!")]
    selected = error_lines[-tail:] if errors_only else decoded[-tail:]
    return {
        "path": str(log_path),
        "exists": True,
        "total_lines": len(decoded),
        "error_count": len(error_lines),
        "lines": selected,
    }
