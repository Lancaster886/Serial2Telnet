"""Locate package resources consistently in source and PyInstaller builds."""

from __future__ import annotations

import sys
from pathlib import Path

_PACKAGE_NAME = Path(__file__).resolve().parent.name


def resource_path(relative: str) -> Path:
    """Return an existing package resource path independent of the current directory."""
    bundle_root = getattr(sys, "_MEIPASS", None)
    source_root = Path(__file__).resolve().parent
    package_root = Path(bundle_root) / _PACKAGE_NAME if bundle_root is not None else source_root
    resource = package_root / relative
    if not resource.is_file():
        raise FileNotFoundError(resource)
    return resource
