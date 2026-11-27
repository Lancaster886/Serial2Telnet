"""Persistent, UI-independent application settings."""

from __future__ import annotations

from collections.abc import Mapping

from PySide6.QtCore import QSettings

from .mcp_config import McpConfig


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

    def load_geometry(self) -> bytes:
        return bytes(self._settings.value("window/geometry", b""))

    def load_mcp(self) -> McpConfig:
        return McpConfig(
            host=self._settings.value("mcp/host", "127.0.0.1", type=str),
            port=self._settings.value("mcp/port", 8765, type=int),
            auth_enabled=self._read_bool("mcp/auth_enabled", False),
            token=self._settings.value("mcp/token", "", type=str),
            auto_start=self._read_bool("mcp/auto_start", True),
        )

    def save_mcp(self, config: McpConfig) -> None:
        config.validate()
        for key in ("host", "port", "auth_enabled", "token", "auto_start"):
            self._settings.setValue(f"mcp/{key}", getattr(config, key))
        self._settings.sync()
        if self._settings.status() != QSettings.Status.NoError:
            raise OSError("无法保存 MCP 配置。")

    def save_geometry(self, geometry: bytes) -> None:
        self._settings.setValue("window/geometry", geometry)
        self._settings.sync()

    def _read_bool(self, key: str, default: bool) -> bool:
        value = self._settings.value(key, default)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def load_profiles(self) -> list[dict[str, object]]:
        count = self._settings.beginReadArray("bridges")
        try:
            profiles = []
            for index in range(count):
                self._settings.setArrayIndex(index)
                profiles.append({
                    **self.load_bridge_values(),
                    "auto_scroll": self._read_bool("auto_scroll", True),
                })
        finally:
            self._settings.endArray()
        # On first launch after an upgrade, use the previous single-bridge settings.
        return profiles or [{
            **self.load_bridge_values(), "auto_scroll": self._read_bool("ui/auto_scroll", True)
        }]

    def save_profiles(self, profiles: list[dict[str, object]]) -> None:
        self._settings.beginWriteArray("bridges", len(profiles))
        try:
            for index, values in enumerate(profiles):
                self._settings.setArrayIndex(index)
                self.save_bridge_values(values)
                self._settings.setValue("auto_scroll", values["auto_scroll"])
        finally:
            self._settings.endArray()
        self._settings.sync()
