# -*- coding: utf-8 -*-
"""窗口与 UI 桥封装（AgentToolkit 的两个既有脚本）。

分工（协议 §10）：
  只读侦查  window_tools.ps1   —— inspect / screenshot / restore，普通权限即可
  输入操作  mvp_ui_bridge.ps1 + ui_client.py —— 必须**管理员**启动一次桥进程
为什么需要管理员：MVP/PCPlatform/VirQt 以较高完整性级别运行，普通终端发的
鼠标键盘消息会被 UIPI 拒绝（error 5）；UIA 只读枚举不受限。

优先级提醒：能用协议接口（Web 属性 / QAppSimulator）就不要走 UI 桥。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

import psutil

from . import paths

WINDOW_ACTIONS = ("inspect", "screenshot", "restore")
CLIENT_OPS = ("inspect", "command", "text", "click", "screenshot", "restore", "close", "exit")
BRIDGE_SCRIPT = "mvp_ui_bridge.ps1"
# 桥只允许操作这三个进程并校验窗口归属（AgentToolkit/README）；MVP_QApp 不在白名单内，
# 因此 QApp 只有只读的 window inspect/screenshot 可用。
BRIDGE_PROCESSES = ("MVPlatform", "PCPlatform", "VirQt")


def _powershell() -> str:
    return shutil.which("powershell.exe") or "powershell.exe"


def window_tools(action: str, process: str = "", out: str = "") -> int:
    script = paths.TOOLKIT / "window_tools.ps1"
    if not script.exists():
        raise SystemExit("找不到 %s" % script)
    if action not in WINDOW_ACTIONS:
        raise SystemExit("只读动作可选: %s" % ", ".join(WINDOW_ACTIONS))
    cmd = [_powershell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
           "-Action", action]
    if process:
        cmd += ["-Process", process]
    if out:
        cmd += ["-Out", str(Path(out).resolve())]
    print("$ " + " ".join('"%s"' % c if " " in c else c for c in cmd))
    return subprocess.run(cmd, cwd=str(paths.TOOLKIT)).returncode


def bridge_running() -> list[psutil.Process]:
    hits = []
    for p in psutil.process_iter(["pid", "cmdline"]):
        try:
            cl = " ".join(p.info.get("cmdline") or [])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if BRIDGE_SCRIPT in cl:
            hits.append(p)
    return hits


def bridge_status() -> int:
    hits = bridge_running()
    if not hits:
        print("UI 桥未运行。启动: mvpcli ui bridge-start（会弹 UAC，需管理员确认）")
        return 1
    for p in hits:
        print("UI 桥运行中 pid=%d（约 40 分钟后自动退出）" % p.pid)
    print("可用: mvpcli ui ops inspect|click|text|command|screenshot|restore|close|exit")
    return 0


def bridge_start() -> int:
    if bridge_running():
        print("UI 桥已在运行，无需重复启动。")
        return 0
    script = paths.TOOLKIT / BRIDGE_SCRIPT
    if not script.exists():
        raise SystemExit("找不到 %s" % script)
    inner = ('Start-Process powershell.exe -Verb RunAs -WindowStyle Hidden -ArgumentList '
             '@("-NoProfile","-ExecutionPolicy","Bypass","-File","%s")' % str(script))
    print("正在请求管理员权限启动 UI 桥（请在 UAC 弹窗点“是”）...")
    r = subprocess.run([_powershell(), "-NoProfile", "-Command", inner])
    if r.returncode != 0:
        print("启动失败（UAC 被取消或非管理员）。只读操作可改用 `mvpcli window ...`。")
        return r.returncode
    return 0


def bridge_stop() -> int:
    hits = bridge_running()
    if not hits:
        print("UI 桥未运行。")
        return 0
    return client(["--op", "exit"])


def ensure_bridge(timeout: float = 15.0) -> bool:
    """确保 UI 桥在运行：没有就自动请求一次 UAC 启动，并等到桥进程就绪。

    这是把“先手动 bridge-start”绑进调用方：run/click 一类命令不再让用户
    自己先跑一条前置命令，而是在需要时自动拉起桥。
    """
    if bridge_running():
        return True
    if bridge_start() != 0:
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        if bridge_running():
            time.sleep(1.0)          # 进程已起，等 ACP/管道就绪
            return True
        time.sleep(0.3)
    print("UI 桥启动后 %.0f 秒内未就绪。" % timeout)
    return False


def client(args: list[str]) -> int:
    script = paths.TOOLKIT / "ui_client.py"
    if not script.exists():
        raise SystemExit("找不到 %s" % script)
    _check_process(args)
    if "--op" in args and "exit" not in args and not ensure_bridge():
        raise SystemExit("无法启动 UI 桥（UAC 被取消？），界面操作未执行。")
    cmd = [sys.executable, str(script), *args]
    print("$ " + " ".join(cmd))
    return subprocess.run(cmd, cwd=str(paths.TOOLKIT)).returncode


def client_capture(args: list[str], timeout: float = 30.0) -> str | None:
    """执行 ui_client 并把 stdout 交给调用方解析（inspect 需要拿 JSON 回包）。"""
    script = paths.TOOLKIT / "ui_client.py"
    if not script.exists():
        raise SystemExit("找不到 %s" % script)
    _check_process(args)
    if not ensure_bridge():
        raise SystemExit("无法启动 UI 桥（UAC 被取消？），界面操作未执行。")
    cmd = [sys.executable, str(script), *args]
    print("$ " + " ".join(cmd))
    try:
        r = subprocess.run(cmd, cwd=str(paths.TOOLKIT), capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        print("ui_client 超时（%.0fs）：先确认桥进程还活着" % timeout)
        return None
    out = (r.stdout or "").strip()
    if r.returncode != 0 and not out:
        print((r.stderr or "").strip())
        return None
    # ui_client 会把 `$ cmd` 之外的内容整体打印；只取从第一个 { 开始的 JSON
    idx = out.find("{")
    return out[idx:] if idx >= 0 else out


def _check_process(args: list[str]) -> None:
    if "--process" not in args:
        return
    proc = args[args.index("--process") + 1]
    if proc and proc not in BRIDGE_PROCESSES:
        raise SystemExit(
            "UI 桥只允许操作 %s（AgentToolkit/README 白名单），收到 --process %s。\n"
            "MVP_QApp 不在白名单内：QApp 的窗口只能只读查看，用 `mvpcli window inspect --process MVP_QApp`；"
            "QApp 的可编程操作请走 `mvpcli qapp sim`。"
            % (", ".join(BRIDGE_PROCESSES), proc))


def ui_op(op: str, process: str, handle, command, control_id, text, x, y, bm, filename) -> int:
    if op not in CLIENT_OPS:
        raise SystemExit("操作可选: %s" % ", ".join(CLIENT_OPS))
    args = ["--op", op]
    if process:
        args += ["--process", process]
    if handle is not None:
        args += ["--handle", str(handle)]
    if command is not None:
        args += ["--command", str(command)]
    if control_id is not None:
        args += ["--control-id", str(control_id)]
    if text is not None:
        args += ["--text", text]
    if x is not None:
        args += ["--x", str(x)]
    if y is not None:
        args += ["--y", str(y)]
    if bm:
        args.append("--bm")
    if filename:
        args += ["--filename", filename]
    return client(args)
