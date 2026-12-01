# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for Flacify standalone binary."""

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = [
    ("../src/flacify/tui/styles.tcss", "flacify/tui"),
]
datas += collect_data_files("textual")

hiddenimports = (
    collect_submodules("textual")
    + collect_submodules("textual_image")
    + collect_submodules("mutagen")
    + collect_submodules("yt_dlp")
    + ["aiosqlite", "pydantic_settings", "numpy"]
)

a = Analysis(
    ["../src/flacify/__main__.py"],
    pathex=["../src"],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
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
    a.binaries,
    a.datas,
    [],
    name="flacify",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
)
