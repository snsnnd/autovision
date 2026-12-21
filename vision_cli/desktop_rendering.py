"""Rendering defaults shared by the two Windows Qt WebEngine shells."""

import os
import sys


def configure_webengine() -> None:
    # Set before importing Qt: both Qt Quick and Chromium composite the view.
    if sys.platform != "win32" or os.environ.get("AUTOVISION_USE_GPU") == "1":
        return
    os.environ.setdefault("QT_QUICK_BACKEND", "software")
    key = "QTWEBENGINE_CHROMIUM_FLAGS"
    flags = os.environ.get(key, "")
    if "--disable-gpu" not in flags.split():
        os.environ[key] = f"{flags} --disable-gpu".strip()
