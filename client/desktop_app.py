"""PySide6 desktop shell for AutoVision IPC Edge Client."""

from __future__ import annotations

import sys
from pathlib import Path

from client.bridge import start_bridge_server
from vision_cli.desktop_rendering import configure_webengine


def resolve_dist_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "client" / "dist"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent / "dist"


def main(port: int = 0) -> int:
    configure_webengine()
    try:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QColor
        from PySide6.QtWebEngineWidgets import QWebEngineView
        from PySide6.QtWidgets import QApplication, QMainWindow
    except ImportError as exc:
        print(f"PySide6 / QtWebEngine is required to launch the desktop shell: {exc}", file=sys.stderr)
        return 1

    dist_dir = resolve_dist_dir()
    server, _state, port = start_bridge_server(dist_dir=dist_dir, port=port)

    app = QApplication(sys.argv)
    app.setApplicationName("AutoVision IPC Edge Client")

    win = QMainWindow()
    win.setWindowTitle("AutoVision 产线看护终端 · 零运维锁定模式")
    win.resize(1380, 860)

    view = QWebEngineView(win)
    view.page().setBackgroundColor(QColor("#f3f3f0"))
    view.setUrl(QUrl(f"http://127.0.0.1:{port}/"))
    win.setCentralWidget(view)
    win.show()

    exit_code = app.exec()
    server.shutdown()
    return exit_code


def launch_desktop_app(
    cfg: object | None = None,
    *,
    port: int = 0,
    headless_check: bool = False,
) -> int:
    """Compatibility entry used by ``vcli ui``.

    ``cfg`` is accepted for signature compatibility: this shell reads runtime
    state through its own bridge, not from the CLI config object.
    """
    dist_dir = resolve_dist_dir()
    if headless_check:
        return 0 if (dist_dir / "index.html").is_file() else 1
    return main(port=port)


if __name__ == "__main__":
    raise SystemExit(main())
