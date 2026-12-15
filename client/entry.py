"""Standalone PyInstaller entrypoint for `vision-client.exe`."""

from __future__ import annotations

import argparse
import os
import sys

from vision_cli.config import RuntimeConfig

from client.desktop_app import launch_desktop_app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vision-client", description="VisionCLI Studio 桌面工作台")
    parser.add_argument("--bin-dir", help="覆盖 MVPlatform 运行目录")
    parser.add_argument("--project-dir", help="覆盖本地视觉工程 XML 目录")
    parser.add_argument("--state-dir", help="覆盖状态与证据存储目录")
    parser.add_argument("--port", type=int, default=0, help="指定本地回环 Bridge 端口（默认随机空闲端口）")
    parser.add_argument("--headless-check", action="store_true", help="无头自检模式：验证桌面壳与前端页面加载后退出")
    args = parser.parse_args(argv)

    cfg = RuntimeConfig.load(
        bin_dir=args.bin_dir,
        project_dir=args.project_dir,
        state_dir=args.state_dir,
    )
    return launch_desktop_app(
        cfg,
        port=args.port,
        headless_check=args.headless_check,
    )


if __name__ == "__main__":
    # Suppress verbose Chromium info logs unless debugging
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu-sandbox --log-level=3")
    raise SystemExit(main(sys.argv[1:]))
