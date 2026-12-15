# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building standalone VisionCLI Studio desktop client (vision-client.exe)."""

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve()

hiddenimports = sorted(
    set(
        collect_submodules("vision_cli")
        + collect_submodules("client")
        + ["psutil", "PIL", "PIL.Image", "PIL.ImageDraw", "PIL.ImageFont"]
    )
)

datas = []
binaries = []

client_dist = ROOT / "client" / "dist"
if not (client_dist / "index.html").is_file():
    raise SystemExit(f"Missing built frontend bundle at {client_dist}. Run Vite build first.")
datas.append((str(client_dist), os.path.join("client", "dist")))

skills_dir = ROOT / "skills" / "vcli"
if skills_dir.is_dir():
    datas.append((str(skills_dir), os.path.join("skills", "vcli")))
docs_dir = ROOT / "docs" / "cli"
if docs_dir.is_dir():
    datas.append((str(docs_dir), os.path.join("docs", "cli")))

for pkg in ("PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineCore", "PySide6.QtWebChannel"):
    p_datas, p_bins, p_hidden = collect_all(pkg)
    datas.extend(p_datas)
    binaries.extend(p_bins)
    hiddenimports.extend(p_hidden)

a = Analysis(
    [str(ROOT / "client" / "entry.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "scipy", "PyQt5", "PyQt6"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="vision-client",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    uac_admin=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="vision_client",
)
