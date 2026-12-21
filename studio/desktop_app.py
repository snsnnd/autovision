"""PySide6 desktop shell for AutoVision Engineer Studio."""

from __future__ import annotations

import sys
from pathlib import Path

from studio.bridge import start_bridge_server
from vision_cli.desktop_rendering import configure_webengine


def resolve_dist_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "studio" / "dist"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent / "dist"


def launch_studio_app(*, headless_check: bool = False) -> int:
    dist_dir = resolve_dist_dir()
    if headless_check:
        return 0 if (dist_dir / "index.html").is_file() else 1
    configure_webengine()
    try:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QColor
        from PySide6.QtWebEngineWidgets import QWebEngineView
        from PySide6.QtWidgets import QApplication, QMainWindow
    except ImportError as exc:
        print(f"PySide6 / QtWebEngine is required: {exc}", file=sys.stderr)
        return 1

    server, _state, port = start_bridge_server(dist_dir=dist_dir, port=0)
    app = QApplication(sys.argv)
    app.setApplicationName("AutoVision Engineer Studio")
    win = QMainWindow()
    win.setWindowTitle("AutoVision Engineer Studio · 工程研发与 Agent 协同工作站")
    win.resize(1460, 900)
    view = QWebEngineView(win)
    view.page().setBackgroundColor(QColor("#f3f3f0"))
    view.setUrl(QUrl(f"http://127.0.0.1:{port}/"))
    win.setCentralWidget(view)
    win.show()
    code = app.exec()
    server.shutdown()
    return code


if __name__ == "__main__":
    raise SystemExit(launch_studio_app())
