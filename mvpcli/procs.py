# -*- coding: utf-8 -*-
"""三个软件的进程管理：查询、启动、优雅停止。

停止策略（AGENTS.md：强杀必须先经用户授权）：
  1. 默认给目标进程的所有可见窗口发 WM_CLOSE，让程序自己走正常退出流程；
  2. 超时仍未退出则如实报告，并提示需要 --force；
  3. 只有显式 --force 才 terminate/kill。
"""
from __future__ import annotations

import ctypes
import subprocess
import time
from ctypes import wintypes

import psutil

from . import paths

WM_CLOSE = 0x0010
WAIT_EXIT_S = 8.0

_user32 = ctypes.windll.user32


def _norm(name: str) -> str:
    return (name or "").rsplit(".", 1)[0].lower()


def running(key: str) -> list[psutil.Process]:
    """返回该软件当前存活的进程列表（含同名子进程）。"""
    want = {_norm(n) for n in paths.spec(key)["process"]}
    out = []
    for p in psutil.process_iter(["pid", "name", "exe", "create_time"]):
        try:
            if _norm(p.info.get("name")) in want:
                out.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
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
    if spec.get("launcher"):
        cmd = ["cmd", "/c", str(spec["launcher"]), *(args or [])]
    else:
        cmd = [str(exe), *(args or [])]

    already = running(key)
    if already and not dry_run:
        print("已在运行，未重复启动: pid=" + ",".join(str(p.pid) for p in already))
        return 3

    if dry_run:
        print("DRY-RUN cwd=%s cmd=%s" % (cwd, " ".join(cmd)))
        return 0

    proc = subprocess.Popen(cmd, cwd=cwd)
    time.sleep(0.3)
    print("已启动 %s(%s) pid=%s" % (spec["label"], key, proc.pid))
    if key == "mvp":
        print("提示: MVPlatform 启动后会先出登录框（协议 §10.1：WM_COMMAND 1 = 确定）。")
    if key == "qapp":
        print("提示: MVP_QApp.cfg 当前 AotuLoadProject=false，会弹工程选择框；"
              "用 `mvpcli cfg set qapp AotuLoadProject=true` 可改为自动加载。")
    return 0


def _close_windows(pid: int) -> int:
    """给指定 pid 的所有可见顶层窗口发 WM_CLOSE，返回发送数量。"""
    found: list[int] = []
    CMPFUNC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lparam):
        wpid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
        if wpid.value == pid and _user32.IsWindowVisible(hwnd):
            found.append(int(hwnd))
        return True

    _user32.EnumWindows(CMPFUNC(cb), 0)
    for h in found:
        _user32.PostMessageW(h, WM_CLOSE, 0, 0)
    return len(found)


def stop(key: str, force: bool = False, timeout: float = WAIT_EXIT_S) -> int:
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
        gone, alive = psutil.wait_procs(procs, timeout=timeout)
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
        print("已强制结束 %s（%d 个进程）" % (spec["label"], len(procs)))
        return 0

    for p in procs:
        try:
            n = _close_windows(p.pid)
            print("  pid=%d 已发送 WM_CLOSE（窗口 %d 个）" % (p.pid, n))
        except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
            print("  pid=%d 无法发送关闭消息: %s" % (p.pid, e))

    deadline = time.time() + timeout
    while time.time() < deadline:
        if not running(key):
            print("%s 已正常退出" % spec["label"])
            return 0
        time.sleep(0.3)

    left = [p.pid for p in running(key)]
    print("超时：%s 仍在运行 pid=%s" % (spec["label"], left))
    if key == "qapp":
        print("  MVP_QApp 退出时可能弹保存提示，需人工确认。")
    if key == "virpcp":
        print("  VirQt 退出会问是否保存配置：想保留磁盘 flash 原样请选 No。")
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
