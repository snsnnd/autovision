"""PySide6 WebEngine desktop shell for AutoVision Server Control Center."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from vision_cli.config import RuntimeConfig

from .bridge import ServerBridgeState, start_bridge_in_background


def launch_server_app(
    cfg: RuntimeConfig | None = None,
    *,
    port: int = 0,
    static_dir: Path | None = None,
    width: int = 1440,
    height: int = 920,
    headless_check: bool = False,
) -> int:
    if headless_check:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu --log-level=3")
    else:
        os.environ.setdefault(
            "QTWEBENGINE_CHROMIUM_FLAGS",
            "--enable-gpu-rasterization --enable-zero-copy --ignore-gpu-blocklist --disable-gpu-sandbox --log-level=3",
        )

    from PySide6.QtCore import QObject, QTimer, QUrl, Slot
    from PySide6.QtGui import QColor
    from PySide6.QtWebChannel import QWebChannel
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineScript
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow

    resolved_cfg = cfg or RuntimeConfig.load()
    state = ServerBridgeState(resolved_cfg, static_dir=static_dir)
    server, actual_port, _thread = start_bridge_in_background(state, host="127.0.0.1", port=port)

    class _ServerDesktopBridge(QObject):
        def __init__(self, win: QMainWindow) -> None:
            super().__init__(win)
            self._win = win

        @Slot(str, result=str)
        def pickDirectory(self, initial_dir: str = "") -> str:
            start = (
                initial_dir.strip()
                if isinstance(initial_dir, str) and Path(initial_dir.strip()).is_dir()
                else str(state.cfg.project_dir)
            )
            chosen = QFileDialog.getExistingDirectory(self._win, "选择目录", start)
            return str(chosen or "")

    app = QApplication.instance() or QApplication(sys.argv)
    win = QMainWindow()
    win.setWindowTitle("AutoVision Server · 控制中心")
    win.resize(width, height)

    view = QWebEngineView(win)
    view.page().setBackgroundColor(QColor("#F3F3F0"))

    channel = QWebChannel(view.page())
    bridge_obj = _ServerDesktopBridge(win)
    channel.registerObject("autovisionServer", bridge_obj)
    view.page().setWebChannel(channel)

    inject_script = QWebEngineScript()
    inject_script.setName("autovision-server-token")
    inject_script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    inject_script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    inject_script.setSourceCode(f"window.__AUTOVISION_SERVER_TOKEN__ = {state.token!r};")
    view.page().scripts().insert(inject_script)

    class _SilentPage(QWebEnginePage):
        def javaScriptConsoleMessage(self, level, message, lineNumber, sourceID) -> None:  # noqa: N802, N803
            return None

    win.setCentralWidget(view)
    view.load(QUrl(f"http://127.0.0.1:{actual_port}/"))

    if headless_check:
        QTimer.singleShot(1500, app.quit)
    else:
        win.show()

    try:
        return int(app.exec())
    finally:
        server.shutdown()
        server.server_close()
