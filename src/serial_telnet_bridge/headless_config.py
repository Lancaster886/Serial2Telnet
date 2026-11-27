"""Strict TOML configuration for the Qt-free Linux daemon."""

import ipaddress
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .mcp_config import McpConfig
from .models import BridgeConfig, SerialConfig, TelnetConfig, validate_bridge_config
from .transfer_config import DavEndpoint


@dataclass(frozen=True)
class DaemonConfig:
    bridges: tuple[BridgeConfig, ...]
    mcp: McpConfig = field(repr=False)
    endpoints: tuple[DavEndpoint, ...] = field(repr=False)
    state_directory: Path
    reconnect_seconds: int = 5
    allowed_hosts: tuple[str, ...] = ()


def keys(table, allowed, section):
    if not isinstance(table, dict) or set(table) - set(allowed):
        raise ValueError(f"Invalid keys/table in {section}")


def load_config(path: Path) -> DaemonConfig:
    with path.open("rb") as source:
        data = tomllib.load(source)
    keys(data, {"service", "mcp", "bridges", "webdav"}, "root")
    service = data.get("service", {})
    keys(service, {"state_directory", "reconnect_seconds"}, "service")
    state = Path(service.get("state_directory", "/var/lib/serial-telnet-bridge"))
    if not PurePosixPath(str(state).replace("\\", "/")).is_absolute():
        raise ValueError("service.state_directory must be absolute")
    retry = service.get("reconnect_seconds", 5)
    if type(retry) is not int or not 0 <= retry <= 3600:
        raise ValueError("reconnect_seconds must be 0..3600 (0 disables reconnect)")
    mcp = data.get("mcp", {})
    keys(mcp, {"host", "port", "token", "token_env", "allowed_hosts"}, "mcp")
    token = secret(mcp, "token")
    config = McpConfig(host=mcp.get("host", "127.0.0.1"), port=mcp.get("port", 8765),
                       auth_enabled=bool(token), token=token)
    if type(config.port) is not int:
        raise ValueError("mcp.port must be an integer")
    config.validate()
    hosts = mcp.get("allowed_hosts", [])
    if not isinstance(hosts, list) or any(
        not isinstance(host, str) or not host or any(c in host for c in "/:*\r\n ")
        for host in hosts
    ):
        raise ValueError("allowed_hosts must contain bare IPv4 addresses or DNS names")
    bridges = []
    ports, listeners = set(), set()
    entries = data.get("bridges", [])
    if not isinstance(entries, list) or not entries:
        raise ValueError("At least one [[bridges]] entry is required")
    for index, entry in enumerate(entries):
        keys(entry, {"device", "baudrate", "bytesize", "stopbits", "parity", "flow_control",
                     "telnet_host", "telnet_port"}, f"bridges[{index}]")
        device = entry.get("device", "")
        if not isinstance(device, str) or not device.startswith("/dev/"):
            raise ValueError("bridge.device must be an explicit /dev/ path")
        serial = SerialConfig(
            device, entry.get("baudrate", 115200), entry.get("bytesize", 8),
            entry.get("stopbits", 1), entry.get("parity", "N"),
            entry.get("flow_control", "none"),
        )
        telnet = TelnetConfig(entry.get("telnet_host", "127.0.0.1"),
                              entry.get("telnet_port", 7000 + index))
        ipaddress.IPv4Address(telnet.host)
        bridge = BridgeConfig(serial, telnet)
        errors = validate_bridge_config(bridge, [device])
        if type(serial.baudrate) is not int or type(serial.bytesize) is not int:
            errors.append("Serial baudrate/bytesize must be integers")
        if errors:
            raise ValueError(f"bridges[{index}]: " + "; ".join(errors))
        real = os.path.realpath(device)
        if real in ports:
            raise ValueError(f"Duplicate serial device: {device}")
        ports.add(real)
        for host, port in [*listeners, (config.host, config.port)]:
            if port == telnet.port and (host == telnet.host or "0.0.0.0" in {host, telnet.host}):
                raise ValueError(f"Conflicting listener port: {port}")
        listeners.add((telnet.host, telnet.port))
        bridges.append(bridge)
    endpoints = []
    davs = data.get("webdav", [])
    if not isinstance(davs, list) or len(davs) > 2:
        raise ValueError("webdav must contain at most two entries")
    for dav in davs:
        keys(dav, {"url", "username", "password", "password_env"}, "webdav")
        endpoint = DavEndpoint(dav.get("url", "").rstrip("/"), dav.get("username", ""),
                               secret(dav, "password"))
        endpoint.validate()
        endpoints.append(endpoint)
    return DaemonConfig(tuple(bridges), config, tuple(endpoints), state, retry, tuple(hosts))


def secret(table, name):
    if name in table and name + "_env" in table:
        raise ValueError(f"Specify {name} or {name}_env, not both")
    if name + "_env" in table:
        variable = table[name + "_env"]
        if not isinstance(variable, str) or not os.environ.get(variable):
            raise ValueError(f"Missing environment variable for {name}")
        return os.environ[variable]
    value = table.get(name, "")
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value
