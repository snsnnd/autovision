# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for AutoVision Server standalone executable."""

from pathlib import Path

ROOT = Path(SPECPATH)
SERVER_DIST = ROOT / "server" / "dist"

datas = []
if SERVER_DIST.is_dir():
    datas.append((str(SERVER_DIST), "server/dist"))

a = Analysis(
    [str(ROOT / "server" / "entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebChannel",
        "vision_cli.domains.hub",
        "vision_cli.hub_client",
        "vision_cli.hub_bundle",
        "vision_cli.hub_runner",
        "vision_cli.hub_ssh",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="autovision-server",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="autovision_server",
)
