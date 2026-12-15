"""PySide6 WebEngine frameless desktop workstation window for VisionCLI Studio."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from vision_cli.config import RuntimeConfig

from .bridge import ClientBridgeState, start_bridge_in_background


def launch_desktop_app(
    cfg: RuntimeConfig | None = None,
    *,
    port: int = 0,
    static_dir: Path | None = None,
    width: int = 1380,
    height: int = 860,
    headless_check: bool = False,
) -> int:
    """Start in-process loopback bridge and display embedded PySide6 QWebEngineView window."""
    if headless_check:
        if "QT_QPA_PLATFORM" not in os.environ:
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
        os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu --log-level=3")
    else:
        # Favor hardware GPU rasterization & zero-copy compositing so Chromium stays locked at monitor refresh
        os.environ.setdefault(
            "QTWEBENGINE_CHROMIUM_FLAGS",
            "--enable-gpu-rasterization --enable-zero-copy --ignore-gpu-blocklist --disable-gpu-sandbox --log-level=3",
        )

    from PySide6.QtCore import QEvent, QFile, QIODevice, QObject, QPoint, Qt, QTimer, QUrl, Slot
    from PySide6.QtGui import QColor, QCursor, QDesktopServices, QIcon
    from PySide6.QtWebChannel import QWebChannel
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineScript
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow

    resolved_cfg = cfg or RuntimeConfig.load()
    state = ClientBridgeState(resolved_cfg, static_dir=static_dir)
    server, actual_port, _thread = start_bridge_in_background(state, host="127.0.0.1", port=port)

    class _DesktopWindowBridge(QObject):
        def __init__(self, win: QMainWindow) -> None:
            super().__init__(win)
            self._win = win

        @Slot()
        def minimize(self) -> None:
            self._win.showMinimized()

        @Slot()
        def toggleMaximize(self) -> None:
            if self._win.isMaximized():
                self._win.showNormal()
            else:
                self._win.showMaximized()

        @Slot()
        def close(self) -> None:
            self._win.close()

        @Slot()
        def startDrag(self) -> None:
            handle = self._win.windowHandle()
            if handle is not None:
                handle.startSystemMove()

        @Slot(result=bool)
        def isMaximized(self) -> bool:
            return bool(self._win.isMaximized())

        @Slot(str, result=str)
        def pickDirectory(self, initial_dir: str = "") -> str:
            start = (
                initial_dir.strip()
                if isinstance(initial_dir, str) and Path(initial_dir.strip()).is_dir()
                else str(state.cfg.bin_dir)
            )
            chosen = QFileDialog.getExistingDirectory(self._win, "选择目录", start)
            return str(chosen or "")

        @Slot(str)
        def openFolder(self, target_path: str) -> None:
            raw = str(target_path or "").strip()
            if not raw:
                return
            p = Path(raw)
            if p.exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(p if p.is_dir() else p.parent)))

    class _EdgeResizeFilter(QObject):
        """Enable smooth 8-direction Windows edge/corner resizing on frameless QMainWindow."""

        MARGIN = 6

        def __init__(self, win: QMainWindow) -> None:
            super().__init__(win)
            self._win = win
            self._cursor_overridden = False

        def _hit_edges(self, global_pos: QPoint) -> Qt.Edge:
            if self._win.isMaximized():
                return Qt.Edge(0)
            local = self._win.mapFromGlobal(global_pos)
            w = self._win.width()
            h = self._win.height()
            if local.x() < 0 or local.y() < 0 or local.x() > w or local.y() > h:
                return Qt.Edge(0)
            edges = Qt.Edge(0)
            if local.x() <= self.MARGIN:
                edges |= Qt.Edge.LeftEdge
            elif local.x() >= w - self.MARGIN:
                edges |= Qt.Edge.RightEdge
            if local.y() <= self.MARGIN:
                edges |= Qt.Edge.TopEdge
            elif local.y() >= h - self.MARGIN:
                edges |= Qt.Edge.BottomEdge
            return edges

        @staticmethod
        def _cursor_for(edges: Qt.Edge) -> Qt.CursorShape | None:
            if edges in (Qt.Edge.LeftEdge | Qt.Edge.TopEdge, Qt.Edge.RightEdge | Qt.Edge.BottomEdge):
                return Qt.CursorShape.SizeFDiagCursor
            if edges in (Qt.Edge.RightEdge | Qt.Edge.TopEdge, Qt.Edge.LeftEdge | Qt.Edge.BottomEdge):
                return Qt.CursorShape.SizeBDiagCursor
            if edges & (Qt.Edge.LeftEdge | Qt.Edge.RightEdge):
                return Qt.CursorShape.SizeHorCursor
            if edges & (Qt.Edge.TopEdge | Qt.Edge.BottomEdge):
                return Qt.CursorShape.SizeVerCursor
            return None

        def eventFilter(self, watched: QObject, event: Any) -> bool:
            etype = event.type()
            if etype == QEvent.Type.MouseMove and self._win.isVisible():
                gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else QCursor.pos()
                edges = self._hit_edges(gpos)
                shape = self._cursor_for(edges)
                if shape is not None:
                    if not self._cursor_overridden:
                        QApplication.setOverrideCursor(shape)
                        self._cursor_overridden = True
                    else:
                        QApplication.changeOverrideCursor(shape)
                elif self._cursor_overridden:
                    QApplication.restoreOverrideCursor()
                    self._cursor_overridden = False
            elif etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else QCursor.pos()
                edges = self._hit_edges(gpos)
                if edges:
                    handle = self._win.windowHandle()
                    if handle is not None and handle.startSystemResize(edges):
                        return True
            elif etype == QEvent.Type.Leave and self._cursor_overridden:
                QApplication.restoreOverrideCursor()
                self._cursor_overridden = False
            return False

    class _StudioPage(QWebEnginePage):
        def javaScriptConsoleMessage(self, level: Any, message: str, line_number: int, source_id: str) -> None:
            if os.environ.get("VCLI_UI_DEBUG") == "1":
                print(f"[ui:{level}] {source_id}:{line_number} {message}", file=sys.stderr)

    class _StudioWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("视觉通用工作台 · VisionCLI")
            self.resize(width, height)
            self.setMinimumSize(1060, 700)
            self.setWindowFlags(
                Qt.WindowType.Window
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowMinimizeButtonHint
                | Qt.WindowType.WindowMaximizeButtonHint
                | Qt.WindowType.WindowCloseButtonHint
            )

            self.view = QWebEngineView(self)
            self.page = _StudioPage(self.view)
            # Match HTML shell background identically to prevent cold-start paint flash
            self.page.setBackgroundColor(QColor("#E9EAEE"))
            self.view.setPage(self.page)

            qwc_file = QFile(":/qtwebchannel/qwebchannel.js")
            if qwc_file.open(QIODevice.OpenModeFlag.ReadOnly):
                raw_js = bytes(qwc_file.readAll()).decode("utf-8", errors="replace")
                qwc_file.close()
                script = QWebEngineScript()
                script.setName("qtwebchannel")
                script.setSourceCode(raw_js)
                script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
                script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
                script.setRunsOnSubFrames(False)
                self.page.scripts().insert(script)

            self.channel = QWebChannel(self.page)
            self.bridge_obj = _DesktopWindowBridge(self)
            self.channel.registerObject("desktopWindow", self.bridge_obj)
            self.page.setWebChannel(self.channel)

            self.setCentralWidget(self.view)
            url = f"http://127.0.0.1:{actual_port}/?token={state.token}"
            self.view.setUrl(QUrl(url))

        def closeEvent(self, event: Any) -> None:
            try:
                state.stop_runner()
            except Exception:
                pass
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
            super().closeEvent(event)

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("视觉通用工作台")
    app.setWindowIcon(QIcon())

    window = _StudioWindow()
    resize_filter = _EdgeResizeFilter(window)
    if not headless_check:
        app.installEventFilter(resize_filter)

    load_state = {"done": False, "ok": False, "shown": False}

    def _reveal_window() -> None:
        if not load_state["shown"] and not headless_check:
            load_state["shown"] = True
            window.show()
            window.raise_()
            window.activateWindow()

    def _quit_headless() -> None:
        window.close()
        app.quit()

    def _on_loaded(ok: bool) -> None:
        load_state["done"] = True
        load_state["ok"] = bool(ok)
        if headless_check:
            QTimer.singleShot(350, _quit_headless)
        else:
            # Slight paint settle eliminates blank frame flash on first reveal
            QTimer.singleShot(80, _reveal_window)

    window.view.loadFinished.connect(_on_loaded)

    if headless_check:
        QTimer.singleShot(6000, _quit_headless)
    else:
        # Fallback reveal guard in case loadFinished stalls
        QTimer.singleShot(2500, _reveal_window)

    rc = int(app.exec())
    try:
        state.stop_runner()
        server.shutdown()
        server.server_close()
    except Exception:
        pass
    if headless_check and not load_state["ok"]:
        return 1
    return rc
