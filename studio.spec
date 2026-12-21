# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

ROOT = Path(SPECPATH)
DIST_DIR = ROOT / "studio" / "dist"

a = Analysis(
    [str(ROOT / "studio" / "entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[(str(DIST_DIR), "studio/dist"), (str(ROOT / "skills" / "vcli"), "skills/vcli")],
    hiddenimports=[
        "studio.bridge",
        "studio.desktop_app",
        "vision_cli.domains.project",
        "vision_cli.domains.route",
        "vision_cli.domains.script",
        "vision_cli.domains.algo",
        "vision_cli.domains.experiment",
        "vision_cli.domains.buffer",
        "vision_cli.domains.hub",
        "vision_cli.domains.memo",
        "vision_cli.domains.skill",
        "vision_cli.history_store",
        "vision_cli.daemon",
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
    name="AutoVisionStudio",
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
    name="AutoVisionStudio",
)
