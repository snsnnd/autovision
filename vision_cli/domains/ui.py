"""Desktop UI launcher domain (`vcli ui`)."""

from __future__ import annotations

from ..config import RuntimeConfig
from ..envelope import CommandResult
from ..errors import CheckFailed


def ui_launch(
    cfg: RuntimeConfig,
    *,
    port: int = 0,
    headless_check: bool = False,
) -> CommandResult:
    """Launch the AutoVision IPC Edge desktop console window."""
    from client.desktop_app import launch_desktop_app

    rc = launch_desktop_app(cfg, port=port, headless_check=headless_check)
    if rc != 0:
        raise CheckFailed(f"桌面工作台异常退出 (returncode={rc})")
    return CommandResult(
        data={"returncode": rc, "headless_check": bool(headless_check)},
        text="AutoVision IPC Edge 已关闭",
    )
