"""Six MCP tools served by the running desktop app over loopback HTTP."""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
from collections.abc import Callable
from typing import Any, Literal

import uvicorn
from mcp.server.fastmcp import FastMCP
from serial.tools import list_ports

from .sessions import SessionHub

LOGGER = logging.getLogger(__name__)


async def _call(function: Callable, *args, **kwargs) -> dict:
    """Keep blocking I/O off the MCP event loop, including on cancellation."""
    cancelled = threading.Event()
    task = asyncio.create_task(asyncio.to_thread(function, *args, cancel=cancelled, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        # Do not leave a worker that may still send after request cancellation.
        await asyncio.shield(task)
        raise


def create_mcp(hub: SessionHub, port_enumerator: Callable = list_ports.comports) -> FastMCP:
    server = FastMCP(
        "Serial Telnet Bridge",
        instructions=(
            "Ask the user which COM port to operate. Attach only to that running bridge. "
            "The user observes through Telnet and only types after you explicitly stop. "
            "Read output between calls; execute sends once and waits. Idle or a matched "
            "prompt does not prove command success. Never automatically retry a timed-out "
            "or uncertain write. Detach and wait for confirmation before telling the user "
            "you have stopped operating. Detach does not stop programs on the device."
        ),
        host="127.0.0.1", stateless_http=True, json_response=True,
    )

    @server.tool()
    async def serial_list() -> dict[str, Any]:
        """List local COM ports and bridges. User selects COM; no automatic identity matching."""
        ports = await asyncio.to_thread(port_enumerator)
        return {
            "ports": [{"port": item.device, "description": item.description} for item in ports],
            "bridges": hub.list_bridges(),
        }

    @server.tool()
    async def serial_attach(
        port: str, encoding: Literal["utf-8", "ascii", "latin-1", "gbk", "gb18030"] = "utf-8",
        newline: Literal["none", "cr", "lf", "crlf"] = "cr",
    ) -> dict[str, Any]:
        """Join an existing running COM bridge without reopening it. Cursor starts at live edge.

        Use serial_read(tail_lines=...) to inspect earlier output. The desktop application
        must already have started this COM bridge with the user's serial parameters.
        """
        return hub.attach(port, encoding, newline)

    @server.tool()
    async def serial_execute(
        session_id: str, command: str, expect: str | None = None,
        timeout_ms: int = 10000, idle_ms: int = 300, max_bytes: int = 16384,
        newline: Literal["none", "cr", "lf", "crlf"] | None = None,
    ) -> dict[str, Any]:
        """Send one command, then capture new RX until regex matches or the deadline expires.

        expect is a regex over decoded text (including ANSI), spanning RX chunks. Without
        expect, collect until idle_ms of silence AFTER new output. Idle is not success.
        Echoed command text can match: choose an output-specific pattern. Device asynchronous
        logs may interleave with replies. max_bytes bounds returned output, not matching.
        Continue truncated output using next_cursor; dropped_bytes indicates overwritten
        history. timeout_ms <= 120000. No retries; exit_code is unknown (null).
        """
        return await _call(
            hub.execute, session_id, command, expect, timeout_ms, idle_ms, max_bytes, newline,
        )

    @server.tool()
    async def serial_read(
        session_id: str, cursor: int | None = None, tail_lines: int | None = None,
        wait_for: str | None = None, timeout_ms: int = 0, max_bytes: int = 16384,
        mode: Literal["text", "hex"] = "text",
    ) -> dict[str, Any]:
        """Read incremental RX, replay from a byte cursor, or peek at last N lines.

        tail_lines does not advance the session cursor and cannot combine with cursor or
        wait_for. wait_for is a regex; it includes buffered bytes from the selected cursor.
        Use attach's next_cursor for new-only waits. Without a pattern, timeout waits for
        data. Output needs no newline. Raw hex is lossless. Cursors belong to this connection
        generation, not another attach after restart. Truncation is pageable; loss is reported.
        """
        return await _call(
            hub.read, session_id, cursor, tail_lines, wait_for, timeout_ms, max_bytes, mode,
        )

    @server.tool()
    async def serial_send(
        session_id: str, data: str, mode: Literal["text", "hex"] = "text",
        newline: Literal["none", "cr", "lf", "crlf"] = "none",
        wait_for: str | None = None, timeout_ms: int = 10000,
        trigger_command: str | None = None,
    ) -> dict[str, Any]:
        """Send text or hex, optionally immediately after matching FUTURE RX via regex.

        Default adds no newline; Ctrl-C is mode=hex,data=03 (not serial BREAK).
        With wait_for, old prompts are ignored and timeout sends nothing. Register before
        the external event you want to catch. Optionally trigger_command sends a command
        using the session newline AFTER recording the live cursor, BEFORE waiting (e.g.
        trigger_command=reboot, wait_for=autoboot, data=' '). A timeout skips the reply,
        not the already-sent trigger. Same-COM AI sends/executes cannot overlap.
        bytes_written means host write completion, not device acknowledgement.
        """
        return await _call(
            hub.send, session_id, data, mode, newline, wait_for, timeout_ms,
            trigger_command=trigger_command,
        )

    @server.tool()
    async def serial_detach(session_id: str) -> dict[str, Any]:
        """Cancel pending AI actions and wait for any in-flight write before returning.

        After detached=true this session cannot send again. Physical bridge and Telnet stay
        open. This does NOT send Ctrl-C or stop device programs. Idempotent; detach every
        session you opened before telling the user all AI operation has stopped.
        """
        return await asyncio.to_thread(hub.detach, session_id)

    return server


class _Server(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, ready: threading.Event):
        super().__init__(config)
        self.ready = ready

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets)
        self.ready.set()


class McpService:
    """Own a loopback listener and background ASGI event loop."""

    def __init__(
        self, hub: SessionHub, port: int = 8765,
        port_enumerator: Callable = list_ports.comports,
    ):
        self.hub = hub
        self.port = port
        self.mcp = create_mcp(hub, port_enumerator)
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self._socket: socket.socket | None = None
        self._error: BaseException | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def start(self) -> str:
        if self._thread is not None:
            raise RuntimeError("MCP service already started")
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", self.port))
            listener.listen(128)
            listener.setblocking(False)
        except OSError:
            listener.close()
            raise
        self._socket = listener
        self.port = listener.getsockname()[1]
        ready = threading.Event()
        server = _Server(
            uvicorn.Config(
                self.mcp.streamable_http_app(), host="127.0.0.1", port=self.port,
                loop="asyncio", http="h11", ws="none", log_config=None,
                access_log=False, timeout_graceful_shutdown=5,
            ), ready,
        )
        self._server = server

        def run() -> None:
            try:
                asyncio.run(server.serve(sockets=[listener]))
            except BaseException as error:
                self._error = error
                LOGGER.exception("MCP service failed")
            finally:
                listener.close()
                ready.set()

        self._thread = threading.Thread(target=run, name="MCP-http", daemon=False)
        self._thread.start()
        if not ready.wait(10) or not server.started:
            server.should_exit = True
            self._thread.join(timeout=10)
            raise RuntimeError(f"MCP service failed to start: {self._error}")
        return self.url

    def stop(self) -> None:
        self.hub.close()
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)
            if self._thread.is_alive():
                LOGGER.error("MCP service has not finished shutting down")
            else:
                self._thread = None
