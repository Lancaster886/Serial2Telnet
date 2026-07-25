"""Filter unused Qt artifacts from PyInstaller TOC collections."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TypeVar

TocEntry = TypeVar("TocEntry", bound=tuple[str, ...])

_OPTIONAL_QT_PREFIXES = (
    "qt6quick",
    "qtquick",
    "qt6qml",
    "qtqml",
    "qt6pdf",
    "qtpdf",
    "qt6opengl",
    "qtopengl",
    "qt6svg",
    "qtsvg",
    "qt6virtualkeyboard",
    "qtvirtualkeyboard",
)
_OPTIONAL_QT_FILENAMES = frozenset(
    {
        "opengl32sw.dll",
        "qpdf.dll",
        "qsvg.dll",
        "qsvgicon.dll",
        "qtvirtualkeyboardplugin.dll",
    }
)


def should_exclude_qt_toc_entry(destination_name: str) -> bool:
    """Return whether a collected destination belongs to an unused Qt component."""
    normalized = destination_name.replace("\\", "/").casefold()
    parts = tuple(part for part in normalized.split("/") if part)
    filename = parts[-1] if parts else ""
    return (
        "qml" in parts
        or filename in _OPTIONAL_QT_FILENAMES
        or filename.startswith(_OPTIONAL_QT_PREFIXES)
    )


def filter_qt_toc_entries(entries: Iterable[TocEntry]) -> list[TocEntry]:
    """Remove unused Qt entries while preserving all retained entries and order."""
    return [entry for entry in entries if not should_exclude_qt_toc_entry(entry[0])]
