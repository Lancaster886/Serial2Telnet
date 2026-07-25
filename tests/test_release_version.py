from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE_VERSION = "0.2.1"
WINDOWS_VERSION = (0, 2, 1, 0)


def _windows_numeric_version(source: str, field: str) -> tuple[int, ...]:
    match = re.search(rf"{field}=\(([^)]+)\)", source)
    assert match is not None, f"Missing {field} in Windows version metadata"
    return tuple(int(part.strip()) for part in match.group(1).split(","))


def test_release_versions_are_consistent() -> None:
    with (ROOT / "pyproject.toml").open("rb") as pyproject_file:
        project_version = tomllib.load(pyproject_file)["project"]["version"]
    version_source = (ROOT / "packaging" / "version_info.txt").read_text(encoding="utf-8")

    assert project_version == RELEASE_VERSION
    assert _windows_numeric_version(version_source, "filevers") == WINDOWS_VERSION
    assert _windows_numeric_version(version_source, "prodvers") == WINDOWS_VERSION
    assert f"StringStruct('FileVersion', '{RELEASE_VERSION}.0')" in version_source
    assert f"StringStruct('ProductVersion', '{RELEASE_VERSION}.0')" in version_source
