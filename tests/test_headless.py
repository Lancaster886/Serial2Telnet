"""Qt-free runtime, config and real POSIX pseudo-terminal integration."""

import asyncio
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import telnetlib3
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from serial_telnet_bridge.headless import HeadlessBridge, HeadlessService
from serial_telnet_bridge.headless_config import DaemonConfig, load_config
from serial_telnet_bridge.mcp_config import McpConfig
from serial_telnet_bridge.mcp_server import McpService
from serial_telnet_bridge.models import BridgeConfig, SerialConfig, TelnetConfig
from serial_telnet_bridge.sessions import SessionHub
from serial_telnet_bridge.transfers import TransferService


def test_import_is_qt_free():
    env = {**os.environ, "PYTHONPATH": str(Path("src").resolve())}
    code = (
        "import sys; import serial_telnet_bridge.headless; "
        "assert not any(x.startswith('PySide6') for x in sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=20)


def test_eight_port_example_and_secrets(monkeypatch):
    for key in ("STB_MCP_TOKEN", "STB_DAV_PRIMARY_PASSWORD", "STB_DAV_BACKUP_PASSWORD"):
        monkeypatch.setenv(key, "example-secret")
    config = load_config(Path("deploy/linux/config.example.toml"))
    assert len(config.bridges) == 8
    assert config.bridges[-1].telnet.port == 11030
    assert config.endpoints[0].password == "example-secret"
    assert "example-secret" not in repr(config)


@pytest.mark.parametrize("extra", [
    '\n[[bridges]]\ndevice="/dev/test"\ntelnet_port=7001',
    '\n[[bridges]]\ndevice="/dev/other"\ntelnet_port=7000',
    '\n[service]\nreconnect_seconds=-1',
    '\n[mcp]\nport=7000',
])
def test_duplicate_devices_listener_conflicts_and_bad_retry(tmp_path, extra):
    path = tmp_path / "config.toml"
    path.write_text('[[bridges]]\ndevice="/dev/test"\ntelnet_port=7000\n' + extra)
    with pytest.raises(ValueError):
        load_config(path)


def test_failed_port_does_not_block_healthy_port_and_shutdown(tmp_path):
    started = threading.Event()
    stopped = threading.Event()

    class FakeBridge:
        def __init__(self, hub, config):
            self.config = config
            self.failed = threading.Event()
            self.worker = None

        def start(self):
            if self.config.serial.port.endswith("missing"):
                raise OSError("missing device")
            self.worker = object()
            started.set()

        def stop(self):
            if self.worker is not None:
                stopped.set()
            self.worker = None

    config = DaemonConfig(
        tuple(BridgeConfig(SerialConfig("/dev/" + name), TelnetConfig())
              for name in ("missing", "working")), McpConfig(port=0), (), tmp_path, 0,
    )
    service = HeadlessService(config, FakeBridge)
    stop = threading.Event()
    worker = threading.Thread(target=service.run, args=(stop,))
    worker.start()
    try:
        assert started.wait(5)
        assert service.bridges[0].worker is None
        assert service.bridges[1].worker is not None
    finally:
        stop.set()
        worker.join(10)
    assert not worker.is_alive() and stopped.is_set()
    assert service.mcp._thread is None


@pytest.mark.skipif(os.name != "posix", reason="Requires Linux pseudo terminals")
def test_eight_real_ptys_mcp_telnet_and_generation_isolation(tmp_path):
    import pty
    import select

    hub = SessionHub()
    bridges, fds = [], []
    service = McpService(hub, port=0, transfer_service=TransferService(hub, [], tmp_path))

    def read_master(fd):
        assert select.select([fd], [], [], 3)[0]
        return os.read(fd, 1024)

    async def scenario(url):
        async with (
            streamable_http_client(url) as (rx, tx, _),
            ClientSession(rx, tx) as client,
        ):
            await client.initialize()
            for index, bridge in enumerate(bridges):
                attached = await client.call_tool("serial_attach", {
                    "port": bridge.config.serial.port,
                })
                sid = attached.structuredContent["session_id"]
                os.write(fds[index][0], f"board-{index}\r\n".encode())
                received = await client.call_tool("serial_read", {
                    "session_id": sid, "wait_for": f"board-{index}", "timeout_ms": 3000,
                })
                assert f"board-{index}" in received.structuredContent["output"]
                await client.call_tool("serial_send", {"session_id": sid, "data": "test"})
                assert await asyncio.to_thread(read_master, fds[index][0]) == b"test"
                await client.call_tool("serial_detach", {"session_id": sid})
            assert len((await client.list_tools()).tools) == 9
            cleanup = await client.call_tool("file_cleanup", {})
            assert not cleanup.isError
            assert cleanup.structuredContent["pending_count"] == 0
        reader, writer = await telnetlib3.open_connection(
            "127.0.0.1", bridges[0].server.bound_address[1], encoding=False,
        )
        try:
            writer.write(b"human\r\n")
            await writer.drain()
            assert await asyncio.to_thread(read_master, fds[0][0]) == b"human\r"
            os.write(fds[0][0], b"observed\r\n")
            assert b"observed" in await asyncio.wait_for(reader.read(100), 3)
        finally:
            writer.close()
            await writer.wait_closed()

    try:
        for _ in range(8):
            master, slave = pty.openpty()
            fds.append((master, slave))
            bridge = HeadlessBridge(hub, BridgeConfig(SerialConfig(os.ttyname(slave)),
                                                       TelnetConfig(port=0)))
            bridges.append(bridge)
            bridge.start()
        asyncio.run(scenario(service.start()))
        old = hub.attach(bridges[0].config.serial.port)["session_id"]
        bridges[0].stop()
        bridges[0].start()
        assert hub.send(old, "do-not-send")["completion_reason"] == "disconnected"
    finally:
        service.stop()
        for bridge in bridges:
            bridge.stop()
        for master, slave in fds:
            os.close(master)
            os.close(slave)


@pytest.mark.skipif(os.name != "posix", reason="POSIX SIGTERM and PTY integration")
def test_cli_process_sigterm_closes_device_and_ports(tmp_path):
    import pty
    import signal
    import socket

    master, slave = pty.openpty()
    with socket.socket() as one, socket.socket() as two:
        one.bind(("127.0.0.1", 0))
        two.bind(("127.0.0.1", 0))
        mcp_port, telnet_port = one.getsockname()[1], two.getsockname()[1]
    config = tmp_path / "config.toml"
    config.write_text(
        f'[service]\nstate_directory="{tmp_path}"\n'
        f'[mcp]\nport={mcp_port}\n[[bridges]]\ndevice="{os.ttyname(slave)}"\n'
        f'telnet_port={telnet_port}\n'
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "serial_telnet_bridge.headless", "--config", str(config)],
        env={**os.environ, "PYTHONPATH": str(Path("src").resolve())},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    ready = threading.Event()
    lines = []

    def read_log():
        for line in process.stdout:
            lines.append(line)
            if " -> Telnet " in line:
                ready.set()

    reader = threading.Thread(target=read_log)
    reader.start()
    try:
        assert ready.wait(10), lines
        process.send_signal(signal.SIGTERM)
        assert process.wait(15) == 0, lines
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", telnet_port)) != 0
        assert not any("PySide6" in line for line in lines)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(5)
        reader.join(5)
        process.stdout.close()
        os.close(master)
        os.close(slave)
