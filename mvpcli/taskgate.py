# -*- coding: utf-8 -*-
"""提权网关：把命令交给“最高权限计划任务”执行，之后不再弹 UAC。

原理：任务以 /RL HIGHEST /IT 创建，`schtasks /run` 启动时直接继承最高权限，
不触发 UAC。CLI 通过 VisionCLI/.jobs/gate 下的文件交换输入输出。
"""
from __future__ import annotations

import getpass
import json
import os
import re
import secrets
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

TASK_NAME = "MVPCLI_Bridge"
from . import paths as _paths  # noqa: E402

CLI_DIR = Path(__file__).resolve().parents[1]
JOB_DIR = _paths.GATE_DIR

WORKER_ENV = "MVPCLI_GATE_WORKER"
PROTOCOL_VERSION = 1

# 计划任务只服务于确实需要窗口/宿主权限的命令。不能把 system task-run
# 变成任意 mvpcli/文件写入的最高权限 shell。
_ALLOWED_MVP_RUN = {"login", "open", "start", "stop", "close"}
_ALLOWED_UI = {"window", "ops"}


def _validate_ui_output(argv: list[str]) -> None:
    """限制最高权限截图输出只能写入 worker checkout 的相对路径。"""
    if len(argv) < 2 or argv[0] != "ui" or argv[1] != "window":
        return
    for index, value in enumerate(argv):
        if value != "--out":
            continue
        if index + 1 >= len(argv):
            raise ValueError("ui window --out 缺少输出路径")
        raw = argv[index + 1]
        candidate = Path(raw)
        if (candidate.is_absolute() or raw.startswith(("/", "\\")) or
                ".." in candidate.parts or ":" in raw):
            raise ValueError("最高权限截图输出必须是 checkout 内的相对路径")


def validate_argv(argv: list[str]) -> list[str]:
    """校验提权 worker 可执行的命令，并返回规范化副本。

    该白名单是有意保守的：普通文件/日志/脚本命令不能通过最高权限任务执行。
    目录 ACL 和计划任务 action 仍需由安装安全检查保证，白名单不是完整安全边界。
    """
    if not isinstance(argv, list) or not argv:
        raise ValueError("提权任务命令不能为空")
    out = []
    for value in argv:
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError("提权任务参数包含非法值")
        if len(value) > 4096:
            raise ValueError("提权任务参数过长")
        out.append(value)
    if any(x in ("--via-task", "--elevate") for x in out):
        raise ValueError("提权 worker 不允许嵌套 --via-task/--elevate")

    if out[0] == "mvp" and len(out) >= 2:
        if out[1] in {"start", "stop"}:
            return out
        if out[1] == "run" and len(out) >= 3 and out[2] in _ALLOWED_MVP_RUN:
            return out
    if out[0] == "ui" and len(out) >= 2 and out[1] in _ALLOWED_UI:
        _validate_ui_output(out)
        return out
    if out[:3] in (["acp", "train", "start"], ["acp", "eval", "run"]):
        return out
    if out[:2] == ["system", "whoami"]:
        return out
    raise ValueError("命令不在提权白名单中: %s" % " ".join(out[:4]))


def _request_id() -> str:
    return secrets.token_urlsafe(24)


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True,
                          text=True, encoding="gbk", errors="replace")


def _norm_path(value: str) -> str:
    return value.strip().strip('"').replace("/", "\\").rstrip("\\").lower()


def _current_user_sid() -> str | None:
    """读取当前登录用户 SID；计划任务 XML 通常保存 SID 而不是用户名。"""
    try:
        r = subprocess.run(["whoami", "/user"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace")
    except OSError:
        return None
    if r.returncode:
        return None
    match = re.search(r"S-\d-\d+(?:-\d+)+", r.stdout or "", flags=re.I)
    return match.group(0).upper() if match else None


def _task_xml_matches(xml_text: str) -> bool:
    """确认任务 action/用户确实指向当前 checkout，而不是只看任务名。"""
    try:
        root = ET.fromstring(xml_text)
    except (ET.ParseError, TypeError):
        return False

    def values(local_name: str) -> list[str]:
        return [e.text.strip() for e in root.iter()
                if e.tag.rsplit("}", 1)[-1] == local_name and e.text and e.text.strip()]

    command = " ".join(values("Command") + values("Arguments"))
    expected_exe = _norm_path(str(Path(sys.executable).resolve()))
    expected_script = _norm_path(str((CLI_DIR / "mvpcli" / "taskd.py").resolve()))
    if expected_exe not in _norm_path(command) or expected_script not in _norm_path(command):
        return False

    principals = values("UserId")
    if principals:
        current_sid = _current_user_sid()
        sid_principals = [p.strip().upper() for p in principals if p.strip().upper().startswith("S-")]
        if sid_principals:
            if not current_sid or current_sid not in sid_principals:
                return False
        else:
            user = getpass.getuser().lower()
            if not any(p.strip().strip(".").lower().rsplit("\\", 1)[-1] == user
                       for p in principals):
                return False
    return True


def exists() -> bool:
    r = _schtasks("/query", "/tn", TASK_NAME, "/xml")
    return r.returncode == 0 and _task_xml_matches(r.stdout)


def status() -> int:
    if not exists():
        print("计划任务 %s：未安装" % TASK_NAME)
        print("安装一次（需要管理员）：mvpcli --elevate system task-install --apply")
        return 1
    r = _schtasks("/query", "/tn", TASK_NAME, "/fo", "LIST", "/v")
    for line in r.stdout.splitlines():
        if any(k in line for k in ("任务名", "TaskName", "运行方式", "Run As User",
                                   "最高", "Highest", "状态", "Status")):
            print(line.strip())
    return 0


def install(apply: bool, limited: bool = False) -> int:
    # 直接跑脚本文件，避免任务环境没有 PYTHONPATH 导致 -m 找不到包
    tr = '"%s" "%s"' % (sys.executable, CLI_DIR / "mvpcli" / "taskd.py")
    cmd = ["/create", "/tn", TASK_NAME, "/tr", tr, "/sc", "once", "/st", "00:00"]
    if not limited:
        cmd += ["/rl", "HIGHEST"]
    cmd += ["/it", "/f"]
    print("# 将创建计划任务 %s（%s权限、仅当前用户登录时运行）"
          % (TASK_NAME, "普通" if limited else "最高"))
    print("# 动作: %s" % tr)
    print("# 说明: 创建需要一次管理员权限；之后 schtasks /run 不再弹 UAC")
    if not apply:
        print("\n预览未执行。确认后加 --apply（需管理员终端）")
        return 0
    r = _schtasks(*cmd)
    if r.returncode != 0:
        raise SystemExit("创建失败（需要管理员）：\n%s" % (r.stderr or r.stdout).strip())
    print("OK 已创建：%s" % TASK_NAME)
    return 0


def remove(apply: bool) -> int:
    if not exists():
        print("计划任务不存在：%s" % TASK_NAME)
        return 0
    if not apply:
        print("预览：将删除计划任务 %s（加 --apply 执行）" % TASK_NAME)
        return 0
    r = _schtasks("/delete", "/tn", TASK_NAME, "/f")
    if r.returncode != 0:
        raise SystemExit("删除失败：%s" % (r.stderr or r.stdout).strip())
    print("OK 已删除")
    return 0


def _pid_alive(pid: int) -> bool:
    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001
        return False


def _acquire_lock() -> None:
    """并发 CLI 会在同一个 JOB_DIR 里互删产物，用排他锁把提权任务串起来（C-JOB）。"""
    JOB_DIR.mkdir(parents=True, exist_ok=True)
    lock = JOB_DIR / "lock"
    for _ in range(50):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            owner = None
            try:
                owner = int(lock.read_text(encoding="utf-8").strip() or 0) or None
            except (OSError, ValueError):
                pass
            if owner and not _pid_alive(owner):
                try:
                    lock.unlink()          # 上次异常退出留下的死锁文件
                except OSError:
                    pass
                continue
            raise SystemExit("另一个提权命令正在执行（pid=%s），请等它结束后重试"
                             % (owner or "未知"))
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
        return
    raise SystemExit("无法获取提权任务锁: %s" % lock)


def run(argv: list[str], timeout: float = 300.0) -> int:
    """通过计划任务执行一条受白名单约束的 mvpcli 命令，返回其退出码。"""
    try:
        argv = validate_argv(argv)
    except ValueError as e:
        raise SystemExit(str(e))
    if not exists():
        print("计划任务未安装，先执行：mvpcli --elevate system task-install --apply",
              file=sys.stderr)
        return 1
    _acquire_lock()
    try:
        return _run_locked(argv, timeout)
    finally:
        try:
            (JOB_DIR / "lock").unlink()
        except OSError:
            pass


def _run_locked(argv: list[str], timeout: float) -> int:
    JOB_DIR.mkdir(parents=True, exist_ok=True)
    request_id = _request_id()
    for name in ("done", "out.bin", "err.bin", "code.txt"):
        (JOB_DIR / name).unlink(missing_ok=True)
    request = {
        "version": PROTOCOL_VERSION,
        "request_id": request_id,
        "argv": argv,
        # worker 永远在本 checkout 运行，不信任调用者 cwd。
        "cwd": str(CLI_DIR),
    }
    (JOB_DIR / "job.json").write_text(
        json.dumps(request, ensure_ascii=False), encoding="utf-8")

    r = _schtasks("/run", "/tn", TASK_NAME)
    if r.returncode != 0:
        print("触发任务失败：%s" % (r.stderr or r.stdout).strip(), file=sys.stderr)
        return 1

    deadline = time.time() + timeout
    while time.time() < deadline:
        done = JOB_DIR / "done"
        if done.exists():
            try:
                if done.read_text(encoding="utf-8").strip() == request_id:
                    break
            except OSError:
                pass
        time.sleep(0.15)
    else:
        _schtasks("/end", "/tn", TASK_NAME)
        print("任务超时（%.0fs），已结束" % timeout, file=sys.stderr)
        return 124

    out = (JOB_DIR / "out.bin").read_bytes() if (JOB_DIR / "out.bin").exists() else b""
    err = (JOB_DIR / "err.bin").read_bytes() if (JOB_DIR / "err.bin").exists() else b""
    code = int((JOB_DIR / "code.txt").read_text().strip() or 0) \
        if (JOB_DIR / "code.txt").exists() else 1
    sys.stdout.buffer.write(out)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(err)
    sys.stderr.buffer.flush()
    return code
