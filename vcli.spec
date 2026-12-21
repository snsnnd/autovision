# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building standalone vcli.exe (supports onedir & onefile via VCLI_BUILD_MODE)."""

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve()
BUILD_MODE = os.environ.get("VCLI_BUILD_MODE", "onedir").strip().lower()
if BUILD_MODE not in ("onedir", "onefile"):
    raise SystemExit(f"Unsupported VCLI_BUILD_MODE={BUILD_MODE!r}; use 'onedir' or 'onefile'")

hiddenimports = sorted(
    set(
        collect_submodules("vision_cli")
        + ["psutil", "PIL", "PIL.Image", "PIL.ImageDraw", "PIL.ImageFont"]
    )
)

datas = []
skills_dir = ROOT / "skills" / "vcli"
if skills_dir.is_dir():
    datas.append((str(skills_dir), os.path.join("skills", "vcli")))
docs_dir = ROOT / "docs" / "cli"
if docs_dir.is_dir():
    datas.append((str(docs_dir), os.path.join("docs", "cli")))
bridge_exe = ROOT / "dist" / "mvp_bridge" / "mvp_bridge.exe"
if bridge_exe.is_file():
    datas.append((str(bridge_exe), os.path.join("dist", "mvp_bridge")))
upgrade_script = ROOT / "scripts" / "upgrade_vcli.ps1"
if upgrade_script.is_file():
    datas.append((str(upgrade_script), os.path.join("scripts")))

a = Analysis(
    [str(ROOT / "tools" / "vcli_entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "scipy", "PyQt5", "PyQt6", "PySide6"],
    noarchive=False,
)
# The bridge must resolve the SDK from the selected MVP runtime, not _internal.
a.binaries = [entry for entry in a.binaries if Path(entry[0]).name.lower() != "mvp_baselib.dll"]
pyz = PYZ(a.pure)

if BUILD_MODE == "onefile":
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="vcli",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        upx_exclude=[],
        runtime_tmpdir=None,
        console=True,
        uac_admin=False,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="vcli",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        uac_admin=False,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="vcli_onedir",
    )
