from __future__ import annotations

import socket

import pytest

from serial_telnet_bridge.models import (
    BridgeConfig,
    SerialConfig,
    ServiceState,
    TelnetConfig,
    validate_bridge_config,
)


def test_service_state_exposes_the_expected_wire_values() -> None:
    assert {state.name: state.value for state in ServiceState} == {
        "STOPPED": "stopped",
        "STARTING": "starting",
        "RUNNING": "running",
        "STOPPING": "stopping",
        "ERROR": "error",
    }


def test_config_defaults_describe_the_standard_local_bridge() -> None:
    serial = SerialConfig(port="COM1")
    telnet = TelnetConfig()

    assert serial == SerialConfig(
        port="COM1",
        baudrate=115200,
        bytesize=8,
        stopbits=1.0,
        parity="N",
        flow_control="none",
    )
    assert telnet == TelnetConfig(host="127.0.0.1", port=7000)
    assert BridgeConfig(serial=serial, telnet=telnet) == BridgeConfig(serial=serial, telnet=telnet)


def test_config_models_are_immutable_and_slotted() -> None:
    config = SerialConfig(port="COM1")

    with pytest.raises((AttributeError, TypeError)):
        config.port = "COM2"  # type: ignore[misc]
    assert not hasattr(config, "__dict__")
    with pytest.raises((AttributeError, TypeError)):
        config.unexpected = "value"  # type: ignore[misc]


@pytest.mark.parametrize("baudrate", [9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600])
def test_serial_kwargs_preserves_every_supported_baudrate(baudrate: int) -> None:
    assert SerialConfig(port="COM1", baudrate=baudrate).to_serial_kwargs()["baudrate"] == baudrate


@pytest.mark.parametrize("bytesize", [5, 6, 7, 8])
def test_serial_kwargs_preserves_every_supported_databit_value(bytesize: int) -> None:
    assert SerialConfig(port="COM1", bytesize=bytesize).to_serial_kwargs()["bytesize"] == bytesize


@pytest.mark.parametrize("stopbits", [1, 1.5, 2])
def test_serial_kwargs_preserves_every_supported_stopbit_value(stopbits: float) -> None:
    assert SerialConfig(port="COM1", stopbits=stopbits).to_serial_kwargs()["stopbits"] == stopbits


@pytest.mark.parametrize("parity", ["N", "E", "O", "M", "S"])
def test_serial_kwargs_preserves_every_supported_parity(parity: str) -> None:
    assert SerialConfig(port="COM1", parity=parity).to_serial_kwargs()["parity"] == parity


def test_validation_rejects_boolean_stopbits() -> None:
    config = BridgeConfig(SerialConfig(port="COM1", stopbits=True), TelnetConfig())

    assert any("停止位" in error for error in validate_bridge_config(config, ["COM1"]))


@pytest.mark.parametrize(
    ("flow_control", "expected_flags"),
    [
        ("none", {"rtscts": False, "xonxoff": False, "dsrdtr": False}),
        ("rtscts", {"rtscts": True, "xonxoff": False, "dsrdtr": False}),
        ("xonxoff", {"rtscts": False, "xonxoff": True, "dsrdtr": False}),
        ("dsrdtr", {"rtscts": False, "xonxoff": False, "dsrdtr": True}),
    ],
)
def test_serial_kwargs_maps_each_flow_control_mode(
    flow_control: str, expected_flags: dict[str, bool]
) -> None:
    kwargs = SerialConfig(port="COM1", flow_control=flow_control).to_serial_kwargs()

    assert {key: kwargs[key] for key in expected_flags} == expected_flags


def test_serial_kwargs_contains_the_complete_default_pyserial_configuration() -> None:
    assert SerialConfig(port="COM1").to_serial_kwargs() == {
        "port": "COM1",
        "baudrate": 115200,
        "bytesize": 8,
        "stopbits": 1.0,
        "parity": "N",
        "rtscts": False,
        "xonxoff": False,
        "dsrdtr": False,
    }


def test_connection_command_uses_the_loopback_address_for_all_interfaces() -> None:
    assert TelnetConfig(host="0.0.0.0", port=7000).connection_command == "telnet <本机IP> 7000"


def test_connection_command_uses_the_configured_host_otherwise() -> None:
    assert TelnetConfig(host="192.168.1.10", port=23).connection_command == "telnet 192.168.1.10 23"


def test_validation_accepts_a_complete_valid_configuration() -> None:
    config = BridgeConfig(SerialConfig(port="COM1"), TelnetConfig(host="127.0.0.1", port=1))

    assert validate_bridge_config(config, ["COM1"]) == []


@pytest.mark.parametrize("port", ["", "   "])
def test_validation_rejects_an_empty_serial_port(port: str) -> None:
    config = BridgeConfig(SerialConfig(port=port), TelnetConfig())

    errors = validate_bridge_config(config, ["COM1"])

    assert any("串口" in error and "选择" in error for error in errors)


def test_validation_rejects_a_serial_port_that_is_not_available() -> None:
    config = BridgeConfig(SerialConfig(port="COM9"), TelnetConfig())

    assert any("COM9" in error for error in validate_bridge_config(config, ["COM1"]))


def test_validation_rejects_an_unsupported_baudrate() -> None:
    config = BridgeConfig(SerialConfig(port="COM1", baudrate=12345), TelnetConfig())

    assert any("波特率" in error for error in validate_bridge_config(config, ["COM1"]))


@pytest.mark.parametrize(
    ("field", "value", "message_fragment"),
    [
        ("bytesize", 9, "数据位"),
        ("stopbits", 3, "停止位"),
        ("parity", "X", "校验"),
        ("flow_control", "invalid", "流控"),
    ],
)
def test_validation_rejects_an_unsupported_serial_conversion_value(
    field: str, value: object, message_fragment: str
) -> None:
    values: dict[str, object] = {"port": "COM1", field: value}
    config = BridgeConfig(SerialConfig(**values), TelnetConfig())  # type: ignore[arg-type]

    assert any(message_fragment in error for error in validate_bridge_config(config, ["COM1"]))


def test_validation_rejects_an_empty_telnet_host() -> None:
    config = BridgeConfig(SerialConfig(port="COM1"), TelnetConfig(host=""))

    assert any("主机" in error for error in validate_bridge_config(config, ["COM1"]))


def test_validation_rejects_an_unresolvable_telnet_host(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_gaierror(*args: object, **kwargs: object) -> None:
        raise socket.gaierror("not resolvable")

    monkeypatch.setattr(socket, "getaddrinfo", raise_gaierror)
    config = BridgeConfig(SerialConfig(port="COM1"), TelnetConfig(host="invalid.example"))

    assert any("解析" in error for error in validate_bridge_config(config, ["COM1"]))


@pytest.mark.parametrize("port", [1, 65535])
def test_validation_accepts_telnet_port_boundaries(port: int) -> None:
    config = BridgeConfig(SerialConfig(port="COM1"), TelnetConfig(port=port))

    assert validate_bridge_config(config, ["COM1"]) == []


@pytest.mark.parametrize("port", [0, 65536])
def test_validation_rejects_telnet_ports_outside_the_tcp_range(port: int) -> None:
    config = BridgeConfig(SerialConfig(port="COM1"), TelnetConfig(port=port))

    assert any("端口" in error for error in validate_bridge_config(config, ["COM1"]))
