"""Non-secret Windows tray preferences shared by the sidecar and Tauri."""

import codecs
import json
import os
import subprocess
import sys
from pathlib import Path

from vision_cli.config import RuntimeConfig


def preferences_path() -> Path:
    return RuntimeConfig.load().state_dir / "edge_desktop.json"


def validate(values: dict) -> dict:
    mode = values.get("render_mode", "auto")
    seconds = values.get("release_seconds", 30)
    fps = values.get("wave_fps", 60)
    if mode not in ("auto", "hardware", "software"):
        raise ValueError("不支持的渲染模式")
    if type(seconds) is not int or not (seconds == 0 or 5 <= seconds <= 3600):
        raise ValueError("释放等待时间应为 5–3600 秒，或 0（不自动释放）")
    if fps not in (30, 60):
        raise ValueError("波形刷新率应为 30 或 60")
    prefs = {"render_mode": mode, "release_seconds": seconds, "wave_fps": fps}
    if "idle_seconds" in values:
        idle = values["idle_seconds"]
        if type(idle) is not int or not (idle == 0 or 5 <= idle <= 86400):
            raise ValueError("空闲时间应为 5–86400 秒，或 0（关闭）")
        prefs["idle_seconds"] = idle
    return prefs


_LOGIN_TASK_NAME = "AutoVisionEdge"


def _decode_task_xml(raw: bytes) -> str:
    # Python's utf-16 codec accepts BOM-less ASCII bytes and silently decodes
    # them into garbage; only choose UTF-16 when there is an explicit BOM or
    # NUL-interleaved text.
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        candidates: tuple[str, ...] = ("utf-16",)
    elif b"\x00" in raw:
        candidates = ("utf-16-le", "utf-16-be", "utf-8", "mbcs")
    else:
        candidates = ("utf-8", "mbcs")
    for encoding in candidates:
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _login_command() -> str:
    exe = Path(sys.executable).resolve()
    launcher = None
    local = os.environ.get("LOCALAPPDATA")
    if local:
        home = Path(local).resolve() / "AutoVisionEdge"
        try:
            exe.relative_to(home / "releases")
            candidate = home / "AutoVisionEdge.exe"
            if candidate.is_file():
                launcher = candidate
        except ValueError:
            pass
    target = launcher or exe.with_name("vision-client.exe")
    return subprocess.list2cmdline([str(target), "--background"])


def _login_task_matches(command: str) -> bool:
    try:
        proc = subprocess.run(
            ["schtasks.exe", "/Query", "/TN", _LOGIN_TASK_NAME, "/XML"],
            capture_output=True, timeout=8, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    xml = _decode_task_xml(proc.stdout)
    # The task must launch the stable launcher (new layout) or legacy client
    # at logon with an elevated token.
    names = {Path(sys.executable).with_name("vision-client.exe").name.casefold(),
             "autovisionedge.exe"}
    return any(name in xml.casefold() for name in names) and "HighestAvailable" in xml and "--background" in xml


def _login_start(enabled: bool | None = None) -> bool:
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return False
    import winreg

    command = _login_command()
    run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    run_name = "AutoVisionEdge"
    if enabled is not None:
        if enabled:
            proc = subprocess.run(
                ["schtasks.exe", "/Create", "/TN", _LOGIN_TASK_NAME,
                 "/TR", command, "/SC", "ONLOGON", "/RL", "HIGHEST", "/F"],
                capture_output=True, text=True, encoding="mbcs", errors="replace",
                timeout=12, check=False,
            )
            if proc.returncode != 0:
                raise OSError("注册高权限开机自启任务失败：" + (proc.stderr or proc.stdout or "").strip()[:200])
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, run_key) as run:
                try:
                    winreg.DeleteValue(run, run_name)
                except FileNotFoundError:
                    pass
        else:
            subprocess.run(
                ["schtasks.exe", "/Delete", "/TN", _LOGIN_TASK_NAME, "/F"],
                capture_output=True, timeout=8, check=False,
            )
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, run_key) as run:
                try:
                    winreg.DeleteValue(run, run_name)
                except FileNotFoundError:
                    pass
    return _login_task_matches(command)


def load() -> dict:
    try:
        values = validate(json.loads(preferences_path().read_text(encoding="utf-8")))
    except (OSError, ValueError, AttributeError):
        values = validate({})
    return {**values, "login_start": _login_start()}


def save(values: dict) -> None:
    prefs = validate(values)
    enabled = values.get("login_start")
    if type(enabled) is not bool:
        raise ValueError("登录启动选项无效")
    path = preferences_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if enabled:
        verified = _login_start() or _login_start(True)
    else:
        # Always reconcile when turning off, including a mismatched/stale task
        # or a legacy HKCU Run entry.
        _login_start(False)
        verified = False
    if verified != enabled:
        raise OSError("未能确认登录启动设置")
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(prefs), encoding="utf-8")
    os.replace(temp, path)
