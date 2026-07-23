# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir definition for the Serial Telnet Bridge."""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all


PROJECT_ROOT = Path(SPECPATH).resolve().parent
SRC_ROOT = PROJECT_ROOT / "src"
PACKAGE_ROOT = SRC_ROOT / "serial_telnet_bridge"
ICON_FILE = PROJECT_ROOT / "assets" / "app.ico"
VERSION_FILE = PROJECT_ROOT / "packaging" / "version_info.txt"

# Qt loads plugins and support libraries dynamically. Collect its complete
# package contents so the onedir distribution works without a developer setup.
pyside_datas, pyside_binaries, pyside_hiddenimports = collect_all("PySide6")
datas = pyside_datas + [(str(PACKAGE_ROOT / "styles.qss"), "serial_telnet_bridge")]
binaries = pyside_binaries
hiddenimports = pyside_hiddenimports

analysis = Analysis(
    [str(PROJECT_ROOT / "main.py")],
    pathex=[str(SRC_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(analysis.pure)
exe_options = {"icon": str(ICON_FILE)} if ICON_FILE.is_file() else {}
exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="SerialTelnetBridge",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    version=str(VERSION_FILE),
    **exe_options,
)
coll = COLLECT(
    exe,
    analysis.binaries,
    analysis.zipfiles,
    analysis.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="SerialTelnetBridge",
)
