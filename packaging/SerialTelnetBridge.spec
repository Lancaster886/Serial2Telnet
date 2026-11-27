# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir definition for the Serial Telnet Bridge."""

import sys
from pathlib import Path

PROJECT_ROOT = Path(SPECPATH).resolve().parent
SRC_ROOT = PROJECT_ROOT / "src"
PACKAGE_ROOT = SRC_ROOT / "serial_telnet_bridge"
ICON_FILE = PROJECT_ROOT / "assets" / "app.ico"
VERSION_FILE = PROJECT_ROOT / "packaging" / "version_info.txt"

sys.path.insert(0, str(PROJECT_ROOT))
from build_support.pyinstaller_qt_filter import filter_qt_toc_entries

# PyInstaller's built-in PySide6 hooks collect the Qt modules and platform
# plugin required by the imports in the application.  Do not collect the
# entire PySide6 distribution: that would add unused WebEngine, QML, PDF,
# Designer and multimedia components to the onedir package.
datas = [(str(PACKAGE_ROOT / "styles.qss"), "serial_telnet_bridge")]
binaries = []
# Uvicorn selects these implementations via import strings at runtime.
hiddenimports = [
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.lifespan.on",
]

analysis = Analysis(
    [str(PROJECT_ROOT / "main.py")],
    pathex=[str(SRC_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # The application only uses QtCore/QtGui/QtWidgets.  Exclude optional
    # Qt bindings whose hooks otherwise pull their large runtime DLLs in.
    excludes=[
        "PySide6.QtQuick",
        "PySide6.QtQml",
        "PySide6.QtPdf",
        "PySide6.QtOpenGL",
        "PySide6.QtSvg",
        "PySide6.QtVirtualKeyboard",
    ],
    noarchive=False,
)
# PySide6's generic hooks may still collect optional native libraries, plugins,
# and data directories after module-graph exclusions. Apply the shared,
# regression-tested filter to both PyInstaller TOC collections.
filtered_binaries = filter_qt_toc_entries(analysis.binaries)
filtered_datas = filter_qt_toc_entries(analysis.datas)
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
    filtered_binaries,
    analysis.zipfiles,
    filtered_datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="SerialTelnetBridge",
)
