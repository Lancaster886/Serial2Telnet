from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FILTER_PATH = ROOT / "build_support" / "pyinstaller_qt_filter.py"


def _load_filter_module():
    assert FILTER_PATH.is_file(), "PyInstaller Qt filter module does not exist"
    spec = importlib.util.spec_from_file_location("pyinstaller_qt_filter", FILTER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "destination",
    [
        "_internal/PySide6/Qt6Quick.dll",
        "_internal/PySide6/Qt6Qml.dll",
        "_internal/PySide6/Qt6QmlMeta.dll",
        "_internal/PySide6/Qt6QmlModels.dll",
        "_internal/PySide6/Qt6QmlWorkerScript.dll",
        "_internal/PySide6/Qt6Pdf.dll",
        "_internal/PySide6/Qt6OpenGL.dll",
        "_internal/PySide6/Qt6Svg.dll",
        "_internal/PySide6/Qt6VirtualKeyboard.dll",
        "_internal/PySide6/opengl32sw.dll",
        "_internal/PySide6/plugins/iconengines/qsvgicon.dll",
        "_internal/PySide6/plugins/imageformats/qpdf.dll",
        "_internal/PySide6/plugins/imageformats/qsvg.dll",
        "_internal/PySide6/plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll",
        "_internal/PySide6/Qt/qml/QtQuick/Controls/plugin.dll",
    ],
)
def test_optional_qt_artifacts_are_excluded(destination: str) -> None:
    module = _load_filter_module()
    assert module.should_exclude_qt_toc_entry(destination)


@pytest.mark.parametrize(
    "destination",
    [
        "_internal/PySide6/Qt6Core.dll",
        "_internal/PySide6/Qt6Gui.dll",
        "_internal/PySide6/Qt6Widgets.dll",
        "_internal/PySide6/plugins/platforms/qwindows.dll",
        "_internal/python312.dll",
        "serial_telnet_bridge/styles.qss",
    ],
)
def test_required_runtime_artifacts_are_preserved(destination: str) -> None:
    module = _load_filter_module()
    assert not module.should_exclude_qt_toc_entry(destination)


def test_filter_is_case_insensitive_and_accepts_windows_paths() -> None:
    module = _load_filter_module()
    assert module.should_exclude_qt_toc_entry(
        r"_INTERNAL\PYSIDE6\PLUGINS\IMAGEFORMATS\QSVG.DLL"
    )


def test_filter_preserves_entry_contents_and_order() -> None:
    module = _load_filter_module()
    core = ("_internal/PySide6/Qt6Core.dll", "C:/qt/Qt6Core.dll", "BINARY")
    quick = ("_internal/PySide6/Qt6Quick.dll", "C:/qt/Qt6Quick.dll", "BINARY")
    style = ("serial_telnet_bridge/styles.qss", "C:/app/styles.qss", "DATA")

    assert module.filter_qt_toc_entries([core, quick, style]) == [core, style]
