from __future__ import annotations

import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings

from serial_telnet_bridge.resources import resource_path
from serial_telnet_bridge.settings import AppSettings


@pytest.fixture
def ini_settings(tmp_path: Path) -> QSettings:
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    settings.clear()
    return settings


def test_app_settings_loads_bridge_and_ui_defaults(ini_settings: QSettings) -> None:
    settings = AppSettings(ini_settings)

    assert settings.load_bridge_values() == {
        "serial_port": "",
        "baudrate": 115200,
        "bytesize": 8,
        "stopbits": 1.0,
        "parity": "N",
        "flow_control": "none",
        "telnet_host": "127.0.0.1",
        "telnet_port": 7000,
    }
    assert settings.load_profiles()[0]["auto_scroll"] is True
    assert settings.load_geometry() == b""


def test_app_settings_round_trips_simple_bridge_values(ini_settings: QSettings) -> None:
    settings = AppSettings(ini_settings)
    values = {
        "serial_port": "COM7",
        "baudrate": 9600,
        "bytesize": 7,
        "stopbits": 1.5,
        "parity": "E",
        "flow_control": "rtscts",
        "telnet_host": "0.0.0.0",
        "telnet_port": 2323,
    }

    settings.save_bridge_values(values)

    assert settings.load_bridge_values() == values
    assert set(ini_settings.allKeys()) == {
        "serial/baudrate",
        "serial/bytesize",
        "serial/flow_control",
        "serial/parity",
        "serial/port",
        "serial/stopbits",
        "telnet/host",
        "telnet/port",
    }


def test_app_settings_parses_boolean_and_preserves_raw_geometry(ini_settings: QSettings) -> None:
    settings = AppSettings(ini_settings)
    geometry = b"\x00window\xffgeometry"

    ini_settings.setValue("ui/auto_scroll", "false")
    ini_settings.setValue("serial/port", "COM9")
    settings.save_geometry(geometry)
    first, = settings.load_profiles()
    assert first["auto_scroll"] is False and first["serial_port"] == "COM9"
    second = {**first, "serial_port": "COM8", "telnet_port": 2323, "auto_scroll": True}
    settings.save_profiles([first, second])
    assert settings.load_profiles() == [first, second]
    settings.save_profiles([second])
    assert settings.load_profiles() == [second]
    assert settings.load_geometry() == geometry


def test_resource_path_uses_the_package_directory_in_source_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    expected = Path(__file__).resolve().parents[1] / "src" / "serial_telnet_bridge" / "__init__.py"

    assert resource_path("__init__.py") == expected


def test_resource_path_uses_the_pyinstaller_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    resource = tmp_path / "serial_telnet_bridge" / "styles.qss"
    resource.parent.mkdir()
    resource.write_text("QWidget {}", encoding="utf-8")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)

    assert resource_path("styles.qss") == resource


def test_resource_path_rejects_missing_resources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    with pytest.raises(FileNotFoundError):
        resource_path("definitely-missing-resource.qss")
