"""Telnetlib3-backed server for forwarding bytes between clients and a serial port."""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Final

import telnetlib3
from telnetlib3.stream_reader import TelnetReader
from telnetlib3.stream_writer import TelnetWriter

from .models import TelnetConfig
from .telnet_input import TelnetInputNormalizer

_QUEUE_SENTINEL: Final = object()
_RECV_SIZE: Final = 4096


class _ClientSession:
    """Own one negotiated client and its bounded serial-output queue."""

    def __init__(
        self,
        reader: TelnetReader,
        writer: TelnetWriter,
        *,
        queue_size: int,
        on_data: Callable[[bytes], None],
        on_closed: Callable[[_ClientSession], None],
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._outgoing: asyncio.Queue[bytes | object] = asyncio.Queue(maxsize=queue_size)
        self._input_normalizer = TelnetInputNormalizer()
        self._on_data = on_data
        self._on_closed = on_closed
        self._closed = False
        self._sender_task: asyncio.Task[None] | None = None
        self._finished = asyncio.Event()

    def enqueue(self, data: bytes) -> None:
        """Queue serial data without blocking the server event loop."""
        if self._closed:
            return
        try:
            self._outgoing.put_nowait(data)
        except asyncio.QueueFull:
            self.close()

    def close(self) -> None:
        """Close the client once and wake its sender."""
        if self._closed:
            return
        self._closed = True
        with suppress(asyncio.QueueFull):
            self._outgoing.put_nowait(_QUEUE_SENTINEL)
        self._writer.close()
        sender = self._sender_task
        if sender is not None and sender is not asyncio.current_task():
            sender.cancel()

    async def run(self) -> None:
        """Forward parsed application input and queued serial output."""
        self._sender_task = asyncio.create_task(self._send_loop())
        try:
            while not self._closed:
                chunk = await self._reader.read(_RECV_SIZE)
                if not chunk:
                    return
                normalized = self._input_normalizer.feed(chunk)
                if normalized:
                    self._on_data(normalized)
        except (ConnectionError, OSError):
            return
        finally:
            self.close()
            sender = self._sender_task
            if sender is not None:
                with suppress(asyncio.CancelledError, ConnectionError, OSError):
                    await sender
            self._finished.set()
            self._on_closed(self)

    async def wait_closed(self) -> None:
        """Wait until both directions of this application session have ended."""
        await self._finished.wait()

    async def _send_loop(self) -> None:
        try:
            while True:
                item = await self._outgoing.get()
                if item is _QUEUE_SENTINEL:
                    return
                self._writer.write(item)
                await self._writer.drain()
        except (ConnectionError, OSError):
            return
        finally:
            self.close()


class TelnetServer:
    """Expose a synchronous bridge API backed by a telnetlib3 asyncio server."""

    def __init__(
        self,
        client_queue_size: int = 256,
        socket_timeout: float = 0.2,
    ) -> None:
        if client_queue_size <= 0:
            raise ValueError("client_queue_size must be positive")
        self._client_queue_size = client_queue_size
        self._socket_timeout = socket_timeout
        self._lifecycle_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._async_server: asyncio.AbstractServer | None = None
        self._bound_address: tuple[str, int] | None = None
        self._sessions: set[_ClientSession] = set()
        self._startup_ready: threading.Event | None = None
        self._startup_error: BaseException | None = None
        self._on_client_data: Callable[[bytes], None] | None = None
        self._on_client_count: Callable[[int], None] | None = None
        self._on_error: Callable[[str, BaseException], None] | None = None

    def start(
        self,
        config: TelnetConfig,
        on_client_data: Callable[[bytes], None],
        on_client_count: Callable[[int], None],
        on_error: Callable[[str, BaseException], None],
    ) -> None:
        """Bind and start the telnetlib3 server before returning."""
        with self._lifecycle_lock:
            with self._state_lock:
                if self._loop_thread is not None:
                    raise RuntimeError("Telnet server is already running")
                loop = asyncio.new_event_loop()
                ready = threading.Event()
                self._loop = loop
                self._startup_ready = ready
                self._startup_error = None
                self._on_client_data = on_client_data
                self._on_client_count = on_client_count
                self._on_error = on_error
                thread = threading.Thread(
                    target=self._run_loop,
                    args=(config, loop, ready),
                    name="TelnetServer-loop",
                )
                self._loop_thread = thread
            thread.start()
            ready.wait()

            with self._state_lock:
                error = self._startup_error
            if error is not None:
                thread.join(timeout=max(self._socket_timeout, 0.1))
                with self._state_lock:
                    if self._loop_thread is thread:
                        self._loop_thread = None
                raise error

    def broadcast(self, serial_data: bytes) -> None:
        """Schedule a non-blocking serial-data broadcast to active clients."""
        data = bytes(serial_data)
        if not data:
            return
        with self._state_lock:
            loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._broadcast_now, data)
        except RuntimeError:
            return

    def stop(self, join_timeout: float = 2.0) -> None:
        """Close the listener and every client; repeated calls are safe."""
        with self._lifecycle_lock:
            with self._state_lock:
                loop = self._loop
                thread = self._loop_thread
            if loop is None or thread is None:
                return
            if thread is threading.current_thread():
                asyncio.create_task(self._shutdown())
                return

            deadline = time.monotonic() + max(0.0, join_timeout)
            try:
                future = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
                future.result(timeout=max(0.0, deadline - time.monotonic()))
            except (concurrent.futures.TimeoutError, RuntimeError):
                pass
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

    @property
    def is_listening(self) -> bool:
        """Whether the asyncio listener is currently accepting clients."""
        with self._state_lock:
            return self._async_server is not None and self._bound_address is not None

    @property
    def bound_address(self) -> tuple[str, int] | None:
        """Return the bound IPv4 host and port while listening."""
        with self._state_lock:
            return self._bound_address

    def _run_loop(
        self,
        config: TelnetConfig,
        loop: asyncio.AbstractEventLoop,
        ready: threading.Event,
    ) -> None:
        asyncio.set_event_loop(loop)
        started = False
        try:
            loop.run_until_complete(self._start_server(config))
            started = True
        except BaseException as error:
            with self._state_lock:
                self._startup_error = error
        finally:
            ready.set()

        try:
            if started:
                loop.run_forever()
        except BaseException as error:
            self._report_runtime_error("Telnet server failed", error)
        finally:
            if started:
                loop.run_until_complete(self._shutdown())
            self._cancel_remaining_tasks(loop)
            loop.close()
            with self._state_lock:
                if self._loop is loop:
                    self._loop = None
                    self._loop_thread = None
                    self._async_server = None
                    self._bound_address = None

    async def _start_server(self, config: TelnetConfig) -> None:
        server = await telnetlib3.create_server(
            config.host,
            config.port,
            shell=self._open_client,
            encoding=False,
            line_mode=False,
            compression=None,
        )
        sockets = server.sockets or []
        if not sockets:
            server.close()
            await server.wait_closed()
            raise RuntimeError("Telnet server did not expose a listening socket")
        address = sockets[0].getsockname()
        with self._state_lock:
            self._async_server = server
            self._bound_address = (str(address[0]), int(address[1]))

    async def _open_client(self, reader: TelnetReader, writer: TelnetWriter) -> None:
        on_data = self._on_client_data
        if on_data is None:
            writer.close()
            return
        session = _ClientSession(
            reader,
            writer,
            queue_size=self._client_queue_size,
            on_data=on_data,
            on_closed=self._remove_client,
        )
        self._sessions.add(session)
        self._notify_client_count()
        await session.run()

    def _broadcast_now(self, data: bytes) -> None:
        for session in tuple(self._sessions):
            session.enqueue(data)

    def _remove_client(self, session: _ClientSession) -> None:
        if session not in self._sessions:
            return
        self._sessions.remove(session)
        self._notify_client_count()

    def _notify_client_count(self) -> None:
        callback = self._on_client_count
        if callback is not None:
            callback(len(self._sessions))

    async def _shutdown(self) -> None:
        with self._state_lock:
            server = self._async_server
            self._async_server = None
            self._bound_address = None
        if server is not None:
            server.close()
            await server.wait_closed()

        sessions = tuple(self._sessions)
        for session in sessions:
            session.close()
        if sessions:
            await asyncio.gather(
                *(session.wait_closed() for session in sessions),
                return_exceptions=True,
            )

    def _report_runtime_error(self, message: str, error: BaseException) -> None:
        callback = self._on_error
        if callback is not None:
            callback(message, error)

    @staticmethod
    def _cancel_remaining_tasks(loop: asyncio.AbstractEventLoop) -> None:
        tasks = tuple(task for task in asyncio.all_tasks(loop) if not task.done())
        for task in tasks:
            task.cancel()
        if tasks:
            with suppress(BaseException):
                loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
