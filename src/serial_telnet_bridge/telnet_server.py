"""Threaded Telnet server for forwarding bytes between clients and a serial port."""

from __future__ import annotations

import queue
import socket
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Final

from .models import TelnetConfig
from .telnet_input import TelnetInputNormalizer
from .telnet_protocol import TelnetProtocolParser, escape_outgoing

_QUEUE_SENTINEL: Final = object()
_RECV_SIZE: Final = 4096


class _ClientSession:
    """Own one client's parser, socket, outgoing queue, and worker threads."""

    def __init__(
        self,
        client_socket: socket.socket,
        *,
        queue_size: int,
        socket_timeout: float,
        on_data: Callable[[bytes], None],
        on_closed: Callable[[_ClientSession], None],
    ) -> None:
        self._socket = client_socket
        self._socket.settimeout(socket_timeout)
        self._outgoing: queue.Queue[bytes | object] = queue.Queue(maxsize=queue_size)
        self._parser = TelnetProtocolParser()
        self._input_normalizer = TelnetInputNormalizer()
        self._on_data = on_data
        self._on_closed = on_closed
        self._stop_event = threading.Event()
        self._close_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._closed = False
        identity = id(self)
        self._recv_thread = threading.Thread(
            target=self._receive_loop,
            name=f"TelnetClient-recv-{identity}",
        )
        self._send_thread = threading.Thread(
            target=self._send_loop,
            name=f"TelnetClient-send-{identity}",
        )

    def start(self) -> None:
        """Start this session's independent send and receive workers."""
        self._send_thread.start()
        self._recv_thread.start()

    def enqueue(self, data: bytes) -> None:
        """Queue escaped serial bytes without blocking the broadcaster."""
        if self._stop_event.is_set():
            return
        try:
            self._outgoing.put_nowait(data)
        except queue.Full:
            self.close()

    def close(self, *, notify: bool = True) -> None:
        """Close this session once and notify its owning server."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._stop_event.set()
            with suppress(OSError):
                self._socket.shutdown(socket.SHUT_RDWR)
            self._socket.close()
            with suppress(queue.Full):
                self._outgoing.put_nowait(_QUEUE_SENTINEL)
        if notify:
            self._on_closed(self)

    def join_until(self, deadline: float) -> None:
        """Join both workers without extending the caller's shared deadline."""
        current = threading.current_thread()
        for thread in (self._recv_thread, self._send_thread):
            if thread is current or not thread.is_alive():
                continue
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def _receive_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    chunk = self._socket.recv(_RECV_SIZE)
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                result = self._parser.feed(chunk)
                if result.response:
                    try:
                        self._send_direct(result.response)
                    except OSError:
                        break
                normalized_data = self._input_normalizer.feed(result.data)
                if normalized_data:
                    self._on_data(normalized_data)
        finally:
            self.close()

    def _send_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    item = self._outgoing.get(timeout=0.1)
                except queue.Empty:
                    continue
                if item is _QUEUE_SENTINEL:
                    return
                try:
                    self._send_direct(item)
                except OSError:
                    return
        finally:
            self.close()

    def _send_direct(self, data: bytes | object) -> None:
        if not isinstance(data, bytes):
            return
        with self._send_lock:
            self._socket.sendall(data)


class TelnetServer:
    """Listen for Telnet clients and isolate each client's I/O state."""

    def __init__(
        self,
        socket_factory: Callable[..., socket.socket] = socket.socket,
        client_queue_size: int = 256,
        socket_timeout: float = 0.2,
    ) -> None:
        if client_queue_size <= 0:
            raise ValueError("client_queue_size must be positive")
        self._socket_factory = socket_factory
        self._client_queue_size = client_queue_size
        self._socket_timeout = socket_timeout
        self._lifecycle_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._clients_lock = threading.Lock()
        self._count_change_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._listen_socket: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._clients: set[_ClientSession] = set()
        self._bound_address: tuple[str, int] | None = None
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
        with self._lifecycle_lock:
            self._start_locked(config, on_client_data, on_client_count, on_error)

    def _start_locked(
        self,
        config: TelnetConfig,
        on_client_data: Callable[[bytes], None],
        on_client_count: Callable[[int], None],
        on_error: Callable[[str, BaseException], None],
    ) -> None:
        with self._state_lock:
            with self._clients_lock:
                cannot_start = (
                    self._listen_socket is not None
                    or self._accept_thread is not None
                    or bool(self._clients)
                )
            if cannot_start:
                raise RuntimeError("Telnet server is already running")

        listener = self._socket_factory(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.settimeout(self._socket_timeout)
            listener.bind((config.host, config.port))
            listener.listen()
            address = listener.getsockname()
            bound_address = (str(address[0]), int(address[1]))
        except BaseException:
            listener.close()
            raise

        stop_event = threading.Event()
        accept_thread = threading.Thread(
            target=self._accept_loop,
            args=(listener, stop_event),
            name="TelnetServer-accept",
        )
        with self._state_lock:
            self._stop_event = stop_event
            self._listen_socket = listener
            self._bound_address = bound_address
            self._on_client_data = on_client_data
            self._on_client_count = on_client_count
            self._on_error = on_error
            self._accept_thread = accept_thread
        try:
            accept_thread.start()
        except BaseException:
            with self._state_lock:
                self._listen_socket = None
                self._bound_address = None
                self._accept_thread = None
            stop_event.set()
            listener.close()
            raise

    def broadcast(self, serial_data: bytes) -> None:
        escaped = escape_outgoing(serial_data)
        with self._clients_lock:
            clients = tuple(self._clients)
        for client in clients:
            client.enqueue(escaped)

    def stop(self, join_timeout: float = 2.0) -> None:
        with self._lifecycle_lock:
            self._stop_locked(join_timeout)

    def _stop_locked(self, join_timeout: float) -> None:
        deadline = time.monotonic() + max(0.0, join_timeout)
        with self._state_lock:
            stop_event = self._stop_event
            stop_event.set()
            listener = self._listen_socket
            self._listen_socket = None
            self._bound_address = None
            accept_thread = self._accept_thread

        if listener is not None:
            listener.close()
        with self._clients_lock:
            clients = tuple(self._clients)
        for client in clients:
            client.close()

        current = threading.current_thread()
        if accept_thread is not None and accept_thread is not current and accept_thread.is_alive():
            accept_thread.join(timeout=max(0.0, deadline - time.monotonic()))
        for client in clients:
            client.join_until(deadline)

        with self._state_lock:
            if self._accept_thread is accept_thread and (
                accept_thread is None or not accept_thread.is_alive()
            ):
                self._accept_thread = None

    @property
    def is_listening(self) -> bool:
        with self._state_lock:
            return self._listen_socket is not None and not self._stop_event.is_set()

    @property
    def bound_address(self) -> tuple[str, int] | None:
        with self._state_lock:
            return self._bound_address

    def _accept_loop(self, listener: socket.socket, stop_event: threading.Event) -> None:
        try:
            while not stop_event.is_set():
                try:
                    client_socket, _address = listener.accept()
                except TimeoutError:
                    continue
                except OSError as error:
                    if not stop_event.is_set():
                        self._handle_accept_error(listener, stop_event, error)
                    return

                on_client_data = self._on_client_data
                if on_client_data is None or stop_event.is_set():
                    client_socket.close()
                    continue
                try:
                    session = _ClientSession(
                        client_socket,
                        queue_size=self._client_queue_size,
                        socket_timeout=self._socket_timeout,
                        on_data=on_client_data,
                        on_closed=self._remove_client,
                    )
                except OSError:
                    client_socket.close()
                    continue
                if not self._add_client(session, stop_event):
                    session.close()
        finally:
            with self._state_lock:
                if self._accept_thread is threading.current_thread():
                    self._accept_thread = None

    def _add_client(self, client: _ClientSession, stop_event: threading.Event) -> bool:
        with self._count_change_lock:
            start_failed = False
            with self._clients_lock:
                if stop_event.is_set():
                    return False
                self._clients.add(client)
                try:
                    client.start()
                except RuntimeError:
                    start_failed = True
                else:
                    count = len(self._clients)
            if start_failed:
                client.close(notify=False)
                client.join_until(time.monotonic() + max(self._socket_timeout, 0.1))
                with self._clients_lock:
                    self._clients.discard(client)
                return False
            callback = self._on_client_count
            if callback is not None:
                callback(count)
        return True

    def _remove_client(self, client: _ClientSession) -> None:
        with self._count_change_lock:
            with self._clients_lock:
                if client not in self._clients:
                    return
                self._clients.remove(client)
                count = len(self._clients)
            callback = self._on_client_count
            if callback is not None:
                callback(count)

    def _handle_accept_error(
        self,
        listener: socket.socket,
        stop_event: threading.Event,
        error: OSError,
    ) -> None:
        stop_event.set()
        with self._state_lock:
            if self._listen_socket is listener:
                self._listen_socket = None
                self._bound_address = None
        listener.close()
        callback = self._on_error
        if callback is not None:
            callback("Telnet accept failed", error)
