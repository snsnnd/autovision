"""Parser registration for ui commands (split from cli.build_parser)."""

from __future__ import annotations

import argparse

from . import CommandContext


def register(sub: argparse._SubParsersAction, common: argparse.ArgumentParser, ctx: CommandContext) -> None:
    ui_dom = ctx.domain("ui")

    ui_p = sub.add_parser("ui", parents=[common], help="启动 AutoVision IPC Edge 桌面控制台（PySide6 WebEngine）")
    ui_p.add_argument("--port", type=int, default=0, help="指定本地回环 Bridge 端口（默认随机空闲端口）")
    ui_p.add_argument("--headless-check", dest="headless_check", action="store_true", help="无头自检桌面壳与前端页面加载")
    ui_p.set_defaults(op="ui.launch", handler=lambda a: ui_dom.ui_launch(
        ctx.cfg(a), port=a.port, headless_check=a.headless_check
    ))
