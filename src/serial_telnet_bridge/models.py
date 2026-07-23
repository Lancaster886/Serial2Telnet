"""Configuration models and validation for the serial-to-Telnet bridge."""

from __future__ import annotations

import socket
from collections.abc import Collection
from dataclasses import dataclass
from enum import Enum

SUPPORTED_BAUDRATES = frozenset({9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600})
SUPPORTED_BYTESIZES = frozenset({5, 6, 7, 8})
SUPPORTED_STOPBITS = frozenset({1, 1.5, 2})
SUPPORTED_PARITIES = frozenset({"N", "E", "O", "M", "S"})
SUPPORTED_FLOW_CONTROLS = frozenset({"none", "rtscts", "xonxoff", "dsrdtr"})


class ServiceState(str, Enum):  # noqa: UP042
    """Lifecycle state for the bridge service."""

    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class SerialConfig:
    """Connection settings for one local serial device."""

    port: str
    baudrate: int = 115200
    bytesize: int = 8
    stopbits: float = 1.0
    parity: str = "N"
    flow_control: str = "none"

    def to_serial_kwargs(self) -> dict[str, object]:
        """Return this configuration in the keyword format expected by pyserial."""
        return {
            "port": self.port,
            "baudrate": self.baudrate,
            "bytesize": self.bytesize,
            "stopbits": self.stopbits,
            "parity": self.parity,
            "rtscts": self.flow_control == "rtscts",
            "xonxoff": self.flow_control == "xonxoff",
            "dsrdtr": self.flow_control == "dsrdtr",
        }


@dataclass(frozen=True, slots=True)
class TelnetConfig:
    """Listening endpoint for Telnet clients."""

    host: str = "127.0.0.1"
    port: int = 7000

    @property
    def connection_command(self) -> str:
        """Return the command a local user can run to connect to this endpoint."""
        host = "<本机IP>" if self.host == "0.0.0.0" else self.host
        return f"telnet {host} {self.port}"


@dataclass(frozen=True, slots=True)
class BridgeConfig:
    """Combined serial and Telnet configuration for a bridge instance."""

    serial: SerialConfig
    telnet: TelnetConfig


def validate_bridge_config(config: BridgeConfig, available_ports: Collection[str]) -> list[str]:
    """Return Chinese validation errors for a bridge configuration without side effects."""
    errors: list[str] = []
    serial = config.serial
    telnet = config.telnet

    if not isinstance(serial.port, str) or not serial.port.strip():
        errors.append("请选择串口。")
    elif serial.port not in available_ports:
        errors.append(f"所选串口不可用：{serial.port}。")

    if serial.baudrate not in SUPPORTED_BAUDRATES:
        errors.append("波特率不受支持。")
    if serial.bytesize not in SUPPORTED_BYTESIZES:
        errors.append("数据位不受支持。")
    is_valid_stopbits = (
        not isinstance(serial.stopbits, bool)
        and isinstance(serial.stopbits, (int, float))
        and serial.stopbits in SUPPORTED_STOPBITS
    )
    if not is_valid_stopbits:
        errors.append("停止位不受支持。")
    if serial.parity not in SUPPORTED_PARITIES:
        errors.append("校验位不受支持。")
    if serial.flow_control not in SUPPORTED_FLOW_CONTROLS:
        errors.append("流控模式不受支持。")

    if not isinstance(telnet.host, str) or not telnet.host.strip():
        errors.append("Telnet 主机不能为空。")
    else:
        try:
            socket.getaddrinfo(telnet.host, None)
        except socket.gaierror:
            errors.append("Telnet 主机无法解析。")

    is_valid_port = (
        not isinstance(telnet.port, bool)
        and isinstance(telnet.port, int)
        and 1 <= telnet.port <= 65535
    )
    if not is_valid_port:
        errors.append("Telnet 端口必须为 1 到 65535 的整数。")

    return errors
