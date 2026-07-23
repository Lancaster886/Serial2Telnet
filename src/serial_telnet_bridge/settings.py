"""Persistent, UI-independent application settings."""

from __future__ import annotations

from collections.abc import Mapping

from PySide6.QtCore import QSettings


class AppSettings:
    """Load and save bridge and UI values through an injectable ``QSettings``."""

    _BRIDGE_FIELDS = {
        "serial_port": ("serial/port", "", str),
        "baudrate": ("serial/baudrate", 115200, int),
        "bytesize": ("serial/bytesize", 8, int),
        "stopbits": ("serial/stopbits", 1.0, float),
        "parity": ("serial/parity", "N", str),
        "flow_control": ("serial/flow_control", "none", str),
        "telnet_host": ("telnet/host", "127.0.0.1", str),
        "telnet_port": ("telnet/port", 7000, int),
    }

    def __init__(self, settings: QSettings | None = None) -> None:
        self._settings = settings or QSettings()

    def load_bridge_values(self) -> dict[str, object]:
        """Return bridge field values using stable settings keys and defaults."""
        return {
            field: self._settings.value(key, default, type=value_type)
            for field, (key, default, value_type) in self._BRIDGE_FIELDS.items()
        }

    def save_bridge_values(self, values: Mapping[str, object]) -> None:
        """Persist plain bridge field values without retaining UI objects."""
        for field, (key, _default, _value_type) in self._BRIDGE_FIELDS.items():
            self._settings.setValue(key, values[field])
        self._settings.sync()

    def load_ui_values(self) -> dict[str, object]:
        """Return UI preferences, including raw window geometry bytes."""
        geometry = self._settings.value("window/geometry", b"")
        return {
            "auto_scroll": self._read_bool("ui/auto_scroll", True),
            "geometry": bytes(geometry),
        }

    def save_ui_values(self, values: Mapping[str, object]) -> None:
        """Persist plain UI values without retaining widget references."""
        self._settings.setValue("ui/auto_scroll", bool(values["auto_scroll"]))
        self._settings.setValue("window/geometry", bytes(values["geometry"]))
        self._settings.sync()

    def _read_bool(self, key: str, default: bool) -> bool:
        value = self._settings.value(key, default)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)
