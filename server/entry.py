"""Standalone entrypoint for AutoVision Server Control Center."""

from __future__ import annotations

import argparse
import sys

from vision_cli.config import RuntimeConfig

from server.desktop_app import launch_server_app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="autovision-server")
    parser.add_argument("--bin-dir", default=None)
    parser.add_argument("--project-dir", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--headless-check", action="store_true")
    args = parser.parse_args(argv)

    cfg = RuntimeConfig.load(
        bin_dir=args.bin_dir,
        project_dir=args.project_dir,
        state_dir=args.state_dir,
    )
    return launch_server_app(cfg, port=args.port, headless_check=args.headless_check)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
