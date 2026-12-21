"""Console sidecar for the Windows Tauri shell. Stdin is the parent lifetime."""

import json
import os
import sys
from pathlib import Path

from client.bridge import start_bridge_server
from client.desktop_preferences import preferences_path


def main() -> None:
    # A Windows login shortcut launches the cached shell without the EXE
    # launcher's environment. Keep the same settings across both entry points.
    if getattr(sys, "frozen", False) and os.environ.get("LOCALAPPDATA"):
        home = Path(os.environ["LOCALAPPDATA"]) / "AutoVisionEdge"
        if Path(sys.executable).resolve().is_relative_to(home / "releases"):
            os.environ.setdefault("VISION_STATE_DIR", str(home / "state"))
    # Frozen daemon workers relaunch sys.executable with the CLI arguments.
    if len(sys.argv) > 1:
        from vision_cli.cli import main as cli_main

        raise SystemExit(cli_main(sys.argv[1:]))
    dist = Path(__file__).resolve().parent / "dist"
    if getattr(sys, "frozen", False):
        dist = Path(sys._MEIPASS) / "client" / "dist"
    if not (dist / "index.html").is_file():
        raise FileNotFoundError(dist / "index.html")
    server, state, port = start_bridge_server(dist, desktop_shell=True)
    try:
        print(json.dumps({"port": port, "initialized": state.is_initialized(),
                          "preferences": str(preferences_path())}), flush=True)
        for command in sys.stdin.buffer:
            if command.strip() == b"pause":
                state.stop_runner()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
