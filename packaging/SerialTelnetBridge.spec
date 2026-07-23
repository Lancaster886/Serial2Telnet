# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir definition for the Serial Telnet Bridge."""

from pathlib import Path

PROJECT_ROOT = Path(SPECPATH).resolve().parent
SRC_ROOT = PROJECT_ROOT / "src"
PACKAGE_ROOT = SRC_ROOT / "serial_telnet_bridge"
ICON_FILE = PROJECT_ROOT / "assets" / "app.ico"
VERSION_FILE = PROJECT_ROOT / "packaging" / "version_info.txt"

# PyInstaller's built-in PySide6 hooks collect the Qt modules and platform
# plugin required by the imports in the application.  Do not collect the
# entire PySide6 distribution: that would add unused WebEngine, QML, PDF,
# Designer and multimedia components to the onedir package.
datas = [(str(PACKAGE_ROOT / "styles.qss"), "serial_telnet_bridge")]
binaries = []
hiddenimports = []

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
