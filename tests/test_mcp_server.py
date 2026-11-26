"""Real HTTP MCP client/server integration, without physical serial hardware."""

import asyncio
import re
import socket
import threading
from types import SimpleNamespace

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from serial_telnet_bridge.mcp_server import McpService, _call
from serial_telnet_bridge.models import BridgeConfig, SerialConfig, TelnetConfig
from serial_telnet_bridge.sessions import SessionHub


def test_http_discovery_execute_history_and_detach():
    hub = SessionHub()
    writes = []

    def write(data):
        writes.append(data)
        marker = re.search(rb"'__MCP_' '([0-9a-f]{32})'", data)
        if marker:
            channel.feed(b"\x1b[32manswer\x1b[0m\r\n__MCP_" + marker[1] + b":1\r\nboard# ")
        else:
            channel.feed(b"answer\r\nboard# ")
        return len(data)

    channel = hub.register(BridgeConfig(SerialConfig("COM8"), TelnetConfig()), write)
    channel.set_state("running")
    service = McpService(
        hub, port=0,
        port_enumerator=lambda: [SimpleNamespace(device="COM8", description="USB Serial")],
    )
    url = service.start()

    async def scenario():
        async with streamable_http_client(url) as (reader, writer, _):  # noqa: SIM117
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                tools = await client.list_tools()
                assert {tool.name for tool in tools.tools} == {
                    "serial_list", "serial_attach", "serial_execute", "serial_read",
                    "serial_send", "serial_detach",
                    "file_probe", "file_transfer", "file_cleanup",
                }

                async def call(name, arguments=None):
                    result = await client.call_tool(name, arguments or {})
                    assert not result.isError, result
                    return result.structuredContent

                inventory = await call("serial_list")
                assert inventory["ports"][0]["port"] == "COM8"
                attached = await call("serial_attach", {"port": "COM8"})
                sid = attached["session_id"]
                result = await call("serial_execute", {
                    "session_id": sid, "command": "help", "expect": "board# ",
                })
                assert result["completion_reason"] == "matched"
                assert result["output"] == "answer\r\nboard# "
                assert writes == [b"help\r"]
                result = await call("serial_read", {"session_id": sid, "tail_lines": 1})
                assert result["output"] == "board# "
                result = await call("serial_execute", {
                    "session_id": sid, "command": "false", "execution_mode": "posix",
                    "clean": True, "expect": "board# ",
                })
                assert result["exit_code"] == 1
                assert result["prompt_matched"]
                assert "\x1b" not in result["clean_output"]
                result = await call("serial_read", {
                    "session_id": sid, "command_id": result["command_id"], "clean": True,
                })
                assert result["command_completed"]
                assert (await call("serial_detach", {"session_id": sid}))["detached"]
                assert channel.state == "running"
                result = await client.call_tool("serial_send", {"session_id": sid, "data": "x"})
                assert result.isError

    try:
        asyncio.run(scenario())
    finally:
        service.stop()
    assert service._thread is None


def test_mcp_detach_can_cancel_another_outstanding_http_request():
    hub = SessionHub()
    writes = []
    channel = hub.register(
        BridgeConfig(SerialConfig("COM8"), TelnetConfig()),
        lambda data: writes.append(data) or len(data),
    )
    channel.set_state("running")
    service = McpService(hub, port=0, port_enumerator=lambda: [])
    url = service.start()
    entered = threading.Event()
    original = hub._collect

    def collect(*args, **kwargs):
        entered.set()
        return original(*args, **kwargs)

    hub._collect = collect

    async def scenario():
        async with streamable_http_client(url) as (reader, writer, _):  # noqa: SIM117
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                result = await client.call_tool("serial_attach", {"port": "COM8"})
                sid = result.structuredContent["session_id"]
                waiting = asyncio.create_task(client.call_tool("serial_send", {
                    "session_id": sid, "data": " ", "wait_for": "autoboot",
                    "timeout_ms": 120000,
                }))
                assert await asyncio.to_thread(entered.wait, 3)
                result = await client.call_tool("serial_detach", {"session_id": sid})
                assert result.structuredContent["detached"]
                channel.feed(b"autoboot")
                result = await asyncio.wait_for(waiting, 3)
                assert result.structuredContent["completion_reason"] == "cancelled"

    try:
        asyncio.run(scenario())
    finally:
        service.stop()
    assert writes == []


def test_request_cancellation_stops_background_sender():
    hub = SessionHub()
    writes = []
    channel = hub.register(
        BridgeConfig(SerialConfig("COM8"), TelnetConfig()),
        lambda data: writes.append(data) or len(data),
    )
    channel.set_state("running")
    sid = hub.attach("COM8")["session_id"]
    entered = threading.Event()
    original = hub._collect

    def collect(*args, **kwargs):
        entered.set()
        return original(*args, **kwargs)

    hub._collect = collect

    async def scenario():
        task = asyncio.create_task(_call(hub.send, sid, " ", wait_for="autoboot"))
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        channel.feed(b"autoboot")

    asyncio.run(scenario())
    assert writes == []


def test_port_conflict_does_not_disable_bridges():
    hub = SessionHub()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        service = McpService(hub, port=listener.getsockname()[1])
        with pytest.raises(OSError):
            service.start()
    channel = hub.register(
        BridgeConfig(SerialConfig("COM8"), TelnetConfig()), lambda data: len(data),
    )
    channel.set_state("running")
    assert hub.attach("COM8")["state"] == "running"
    service.stop()


def test_bearer_auth_guards_http_and_accepts_authenticated_mcp():
    hub = SessionHub()
    service = McpService(
        hub, port=0, host="0.0.0.0", token="test-secret", port_enumerator=lambda: [],
    )
    url = service.start()

    async def scenario():
        async with httpx.AsyncClient() as http:
            for headers in ({}, {"Authorization": "Bearer wrong"}):
                response = await http.post(url, headers=headers, json={})
                assert response.status_code == 401
                assert response.headers["www-authenticate"] == "Bearer"
                assert "test-secret" not in response.text
        async with (
            httpx.AsyncClient(headers={"Authorization": "Bearer test-secret"}) as http,
            streamable_http_client(url, http_client=http) as (reader, writer, _),
            ClientSession(reader, writer) as client,
        ):
            await client.initialize()
            assert len((await client.list_tools()).tools) == 9

    try:
        asyncio.run(scenario())
    finally:
        service.stop()


def test_service_restart_reuses_history_but_not_ai_sessions():
    hub = SessionHub()
    channel = hub.register(
        BridgeConfig(SerialConfig("COM8"), TelnetConfig()), lambda data: len(data),
    )
    channel.set_state("running")
    first = McpService(hub, port=0)
    first.start()
    old = hub.attach("COM8")["session_id"]
    first.stop()
    channel.feed(b"still observing")
    # Creating bridges remains possible while MCP is off.
    hub.register(BridgeConfig(SerialConfig("COM9"), TelnetConfig()), lambda data: len(data))
    with pytest.raises(RuntimeError):
        hub.attach("COM8")
    second = McpService(hub, port=first.port, token="new-token")
    second.start()
    try:
        with pytest.raises(ValueError):
            hub.send(old, "x")
        new = hub.attach("COM8")["session_id"]
        assert hub.read(new, tail_lines=1)["output"] == "still observing"
    finally:
        second.stop()
