"""Safe delayed restart of the running AutoVision Edge desktop client.

The restart helper is detached so it survives the bridge/sidecar process it is
about to stop.  It kills only the Tauri shell (``vision-client.exe``); the
Python sidecar exits through stdin EOF when its parent disappears, while the
resident daemon is left untouched.
"""

from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path
from typing import Any

from .errors import RuntimeFailure


def find_edge_root(start: str | Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if start is not None:
        candidates.append(Path(start).resolve())
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "AutoVisionEdge")
    for base in candidates:
        current = base
        for _ in range(6):
            if (current / "current.txt").is_file() and (current / "AutoVisionEdge.exe").is_file():
                return current
            if current.parent == current:
                break
            current = current.parent
    return None


def _process_name(pid: int) -> str:
    try:
        import psutil

        return str(psutil.Process(pid).name() or "").lower()
    except Exception:
        return ""


def _list_edge_processes(root: Path) -> tuple[list[int], list[tuple[int, int]]]:
    import psutil

    resolved = root.resolve()
    ui: list[tuple[float, int]] = []
    bridges: list[tuple[int, int]] = []
    for proc in psutil.process_iter(["pid", "name", "exe", "ppid"]):
        try:
            exe = proc.info.get("exe")
            if not exe:
                continue
            exe_path = Path(exe).resolve()
            if exe_path != resolved and resolved not in exe_path.parents:
                continue
            name = str(proc.info.get("name") or exe_path.name).lower()
            pid = int(proc.info.get("pid") or 0)
            ppid = int(proc.info.get("ppid") or 0)
            if not pid:
                continue
            if name == "vision-client.exe":
                try:
                    created = float(proc.create_time())
                except Exception:
                    created = 0.0
                ui.append((created, pid))
            elif name in ("vision-bridge.exe", "vision-bridge"):
                bridges.append((pid, ppid))
        except Exception:
            continue
    ui_pids = [pid for _, pid in sorted(ui, reverse=True)]
    return ui_pids, bridges


def resolve_restart_targets(
    root: str | Path,
    *,
    ui_pid: int | None = None,
    sidecar_pid: int | None = None,
) -> dict[str, Any]:
    edge_root = find_edge_root(root)
    if edge_root is None:
        fallback = Path(root).expanduser().resolve()
        if (fallback / "AutoVisionEdge.exe").is_file():
            edge_root = fallback
        else:
            raise RuntimeFailure("未找到已安装的 AutoVision Edge 启动器（AutoVisionEdge.exe）")
    launcher = edge_root / "AutoVisionEdge.exe"
    if not launcher.is_file():
        raise RuntimeFailure(f"缺少 Edge 稳定启动器: {launcher}")
    ui_pids, bridges = _list_edge_processes(edge_root)
    if ui_pid is None or int(ui_pid) not in ui_pids:
        if ui_pids:
            ui_pid = ui_pids[0]
        elif ui_pid and _process_name(int(ui_pid)) == "vision-client.exe":
            ui_pids = [int(ui_pid)]
        else:
            raise RuntimeFailure("未找到正在运行的 AutoVision Edge 桌面客户端（vision-client.exe）")
    sidecar = int(sidecar_pid) if sidecar_pid else None
    if sidecar is None:
        direct = [pid for pid, ppid in bridges if ppid == int(ui_pid)]
        if direct:
            sidecar = direct[0]
    return {
        "root": str(edge_root),
        "launcher": str(launcher),
        "ui_pid": int(ui_pid),
        "sidecar_pid": sidecar,
    }


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def schedule_edge_restart(
    root: str | Path,
    *,
    ui_pid: int | None = None,
    sidecar_pid: int | None = None,
    delay_seconds: float = 1.5,
) -> dict[str, Any]:
    """Schedule a detached PowerShell helper to stop and relaunch Edge."""
    if os.name != "nt":
        raise RuntimeFailure("自动重启 Edge 客户端仅支持 Windows")
    targets = resolve_restart_targets(root, ui_pid=ui_pid, sidecar_pid=sidecar_pid)
    delay_ms = max(200, int(float(delay_seconds) * 1000))
    ui = int(targets["ui_pid"])
    sidecar = targets.get("sidecar_pid")
    launcher = _ps_quote(targets["launcher"])
    working = _ps_quote(targets["root"])
    sidecar_block = ""
    if sidecar:
        sp = int(sidecar)
        sidecar_block = (
            f"$deadline = (Get-Date).AddSeconds(8)\n"
            f"while ((Get-Process -Id {sp} -ErrorAction SilentlyContinue) -and ((Get-Date) -lt $deadline)) "
            f"{{ Start-Sleep -Milliseconds 200 }}\n"
            f"if (Get-Process -Id {sp} -ErrorAction SilentlyContinue) "
            f"{{ Stop-Process -Id {sp} -Force }}\n"
        )
    script = (
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        f"Start-Sleep -Milliseconds {delay_ms}\n"
        f"if (Get-Process -Id {ui} -ErrorAction SilentlyContinue) {{ Stop-Process -Id {ui} -Force }}\n"
        + sidecar_block
        + "Start-Sleep -Milliseconds 600\n"
        f"Start-Process -FilePath {launcher} -WorkingDirectory {working}\n"
    )
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    argv = [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
        "-EncodedCommand", encoded,
    ]
    flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    try:
        proc = subprocess.Popen(argv, creationflags=flags | breakaway, **popen_kwargs)
    except OSError:
        proc = subprocess.Popen(argv, creationflags=flags, **popen_kwargs)
    return {
        "scheduled": True,
        "delay_seconds": round(delay_ms / 1000.0, 3),
        "helper_pid": proc.pid,
        "ui_pid": ui,
        "sidecar_pid": sidecar,
        "edge_root": targets["root"],
        "launcher": targets["launcher"],
    }
