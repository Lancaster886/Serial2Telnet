"""Tests for the threaded Telnet server and isolated client sessions."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable

import pytest
import telnetlib3

from serial_telnet_bridge.models import TelnetConfig
from serial_telnet_bridge.telnet_server import TelnetServer

IAC = b"\xff"
DO = b"\xfd"
WONT = b"\xfc"


def test_telnet_library_is_available() -> None:
    assert tuple(map(int, telnetlib3.__version__.split(".")[:2])) >= (4, 0)


class CallbackRecorder:
    """Thread-safe-enough callback state with polling-friendly lists."""

    def __init__(self) -> None:
        self.data: list[bytes] = []
        self.counts: list[int] = []
        self.errors: list[tuple[str, BaseException]] = []

    def start(self, server: TelnetServer) -> None:
        server.start(
            TelnetConfig(host="127.0.0.1", port=0),
            self.data.append,
            self.counts.append,
            lambda message, error: self.errors.append((message, error)),
        )


class FailingBindSocket:
    """Minimal listening socket double whose bind fails synchronously."""

    def __init__(self, error: OSError) -> None:
        self.error = error
        self.closed = False

    def setsockopt(self, *_args: object) -> None:
        pass

    def settimeout(self, _timeout: float) -> None:
        pass

    def bind(self, _address: tuple[str, int]) -> None:
        raise self.error

    def close(self) -> None:
        self.closed = True


class FailingAcceptSocket:
    """Minimal listener that fails only once the accept thread is running."""

    def __init__(self, error: OSError) -> None:
        self.error = error
        self.closed = threading.Event()

    def setsockopt(self, *_args: object) -> None:
        pass

    def settimeout(self, _timeout: float) -> None:
        pass

    def bind(self, _address: tuple[str, int]) -> None:
        pass

    def listen(self) -> None:
        pass

    def getsockname(self) -> tuple[str, int]:
        return ("127.0.0.1", 43210)

    def accept(self) -> tuple[socket.socket, tuple[str, int]]:
        raise self.error

    def close(self) -> None:
        self.closed.set()


class PausingBindSocket:
    """Real listener wrapper that exposes an in-progress bind transition."""

    def __init__(self) -> None:
        self._wrapped = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.bind_started = threading.Event()
        self.allow_bind = threading.Event()

    def setsockopt(self, *args: object) -> None:
        self._wrapped.setsockopt(*args)

    def settimeout(self, timeout: float) -> None:
        self._wrapped.settimeout(timeout)

    def bind(self, address: tuple[str, int]) -> None:
        self.bind_started.set()
        self.allow_bind.wait()
        self._wrapped.bind(address)

    def listen(self) -> None:
        self._wrapped.listen()

    def getsockname(self) -> tuple[str, int]:
        host, port = self._wrapped.getsockname()
        return str(host), int(port)

    def accept(self) -> tuple[socket.socket, tuple[str, int]]:
        return self._wrapped.accept()

    def close(self) -> None:
        self.allow_bind.set()
        self._wrapped.close()


class BlockingSendSocket:
    """Accepted-socket wrapper that keeps the first send busy until closed."""

    def __init__(self, wrapped: socket.socket) -> None:
        self._wrapped = wrapped
        self.send_started = threading.Event()
        self._closed = threading.Event()

    def settimeout(self, timeout: float) -> None:
        self._wrapped.settimeout(timeout)

    def recv(self, size: int) -> bytes:
        return self._wrapped.recv(size)

    def sendall(self, data: bytes) -> None:
        self.send_started.set()
        self._closed.wait()
        if self._closed.is_set():
            raise OSError("blocked client closed")
        self._wrapped.sendall(data)

    def shutdown(self, how: int) -> None:
        self._wrapped.shutdown(how)

    def close(self) -> None:
        self._closed.set()
        self._wrapped.close()


class FailingSendSocket:
    """Accepted-socket wrapper whose network writes always fail."""

    def __init__(self, wrapped: socket.socket) -> None:
        self._wrapped = wrapped

    def settimeout(self, timeout: float) -> None:
        self._wrapped.settimeout(timeout)

    def recv(self, size: int) -> bytes:
        return self._wrapped.recv(size)

    def sendall(self, _data: bytes) -> None:
        raise OSError("client send failed")

    def shutdown(self, how: int) -> None:
        self._wrapped.shutdown(how)

    def close(self) -> None:
        self._wrapped.close()


class FailingRecvSocket:
    """Accepted-socket wrapper with a test-controlled receive failure."""

    def __init__(self, wrapped: socket.socket) -> None:
        self._wrapped = wrapped
        self.recv_started = threading.Event()
        self.allow_failure = threading.Event()

    def settimeout(self, timeout: float) -> None:
        self._wrapped.settimeout(timeout)

    def recv(self, _size: int) -> bytes:
        self.recv_started.set()
        self.allow_failure.wait()
        raise OSError("client recv failed")

    def sendall(self, data: bytes) -> None:
        self._wrapped.sendall(data)

    def shutdown(self, how: int) -> None:
        self._wrapped.shutdown(how)

    def close(self) -> None:
        self.allow_failure.set()
        self._wrapped.close()


WrappedClient = BlockingSendSocket | FailingSendSocket | FailingRecvSocket


class WrappingListener:
    """Real loopback listener that wraps only the first accepted client."""

    def __init__(
        self,
        wrapper_factory: Callable[[socket.socket], WrappedClient] = BlockingSendSocket,
    ) -> None:
        self._wrapped = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.first_client: WrappedClient | None = None
        self._wrapper_factory = wrapper_factory
        self._accept_count = 0

    def setsockopt(self, *args: object) -> None:
        self._wrapped.setsockopt(*args)

    def settimeout(self, timeout: float) -> None:
        self._wrapped.settimeout(timeout)

    def bind(self, address: tuple[str, int]) -> None:
        self._wrapped.bind(address)

    def listen(self) -> None:
        self._wrapped.listen()

    def getsockname(self) -> tuple[str, int]:
        host, port = self._wrapped.getsockname()
        return str(host), int(port)

    def accept(self) -> tuple[socket.socket | WrappedClient, tuple[str, int]]:
        client, address = self._wrapped.accept()
        self._accept_count += 1
        if self._accept_count == 1:
            self.first_client = self._wrapper_factory(client)
            return self.first_client, address
        return client, address

    def close(self) -> None:
        self._wrapped.close()


def test_start_bind_failure_is_synchronous_and_leaves_server_stopped() -> None:
    bind_error = OSError("address unavailable")
    listener = FailingBindSocket(bind_error)
    server = TelnetServer(socket_factory=lambda *_args: listener)

    with pytest.raises(OSError, match="address unavailable") as caught:
        server.start(
            TelnetConfig(host="127.0.0.1", port=7000),
            lambda _data: None,
            lambda _count: None,
            lambda _message, _error: None,
        )

    assert caught.value is bind_error
    assert listener.closed
    assert not server.is_listening
    assert server.bound_address is None
    assert not _server_threads()


def test_runtime_accept_failure_reports_error() -> None:
    accept_error = OSError("accept failed")
    listener = FailingAcceptSocket(accept_error)
    server = TelnetServer(socket_factory=lambda *_args: listener)
    recorder = CallbackRecorder()

    recorder.start(server)

    assert _wait_until(lambda: bool(recorder.errors))
    assert recorder.errors == [("Telnet accept failed", accept_error)]
    assert _wait_until(lambda: not server.is_listening)
    server.stop()


def test_stop_serializes_with_start_in_progress() -> None:
    listener = PausingBindSocket()
    server = TelnetServer(socket_factory=lambda *_args: listener)
    start_done = threading.Event()
    stop_started = threading.Event()
    stop_done = threading.Event()

    def start_server() -> None:
        try:
            server.start(
                TelnetConfig(host="127.0.0.1", port=0),
                lambda _data: None,
                lambda _count: None,
                lambda _message, _error: None,
            )
        finally:
            start_done.set()

    def stop_server() -> None:
        stop_started.set()
        server.stop()
        stop_done.set()

    starter = threading.Thread(target=start_server)
    stopper = threading.Thread(target=stop_server)
    starter.start()
    assert listener.bind_started.wait(timeout=1)
    stopper.start()
    assert stop_started.wait(timeout=1)
    stop_returned_before_bind = stop_done.wait(timeout=0.1)
    listener.allow_bind.set()
    starter.join(timeout=1)
    stopper.join(timeout=1)
    listening_after_stop = server.is_listening
    server.stop()

    assert start_done.is_set()
    assert stop_done.is_set()
    assert not stop_returned_before_bind
    assert not listening_after_stop


@pytest.mark.parametrize("queue_size", [0, -1])
def test_client_queue_size_must_be_positive(queue_size: int) -> None:
    with pytest.raises(ValueError, match="client_queue_size must be positive"):
        TelnetServer(client_queue_size=queue_size)


def test_two_clients_receive_one_iac_escaped_broadcast() -> None:
    server, recorder = _start_real_server()
    first = _connect(server)
    second = _connect(server)
    try:
        assert _wait_until(lambda: recorder.counts[-1:] == [2])
        assert recorder.counts == [1, 2]

        server.broadcast(b"a\xffb")

        assert _recv_exact(first, 4) == b"a\xff\xffb"
        assert _recv_exact(second, 4) == b"a\xff\xffb"
        assert recorder.errors == []
    finally:
        first.close()
        second.close()
        server.stop()


def test_negotiation_is_replied_only_to_sender_and_never_forwarded() -> None:
    server, recorder = _start_real_server()
    sender = _connect(server)
    observer = _connect(server)
    try:
        assert _wait_until(lambda: recorder.counts[-1:] == [2])
        observer.settimeout(0.1)

        sender.sendall(IAC + DO + b"\x01")

        assert _recv_exact(sender, 3) == IAC + WONT + b"\x01"
        with pytest.raises(socket.timeout):
            observer.recv(1)
        assert recorder.data == []

        sender.sendall(b"\x00plain")

        assert _wait_until(lambda: recorder.data == [b"\x00plain"])
    finally:
        sender.close()
        observer.close()
        server.stop()


def test_client_crlf_is_normalized_to_one_serial_terminator() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        assert _wait_until(lambda: recorder.counts[-1:] == [1])

        client.sendall(b"pwd\r\n")

        assert _wait_until(lambda: recorder.data == [b"pwd\r"])
    finally:
        client.close()
        server.stop()


def test_client_crlf_split_across_reads_is_normalized() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        assert _wait_until(lambda: recorder.counts[-1:] == [1])

        client.sendall(b"pwd\r")
        assert _wait_until(lambda: recorder.data == [b"pwd\r"])
        client.sendall(b"\nx")

        assert _wait_until(lambda: recorder.data == [b"pwd\r", b"x"])
    finally:
        client.close()
        server.stop()


def test_clients_have_independent_input_normalizer_state() -> None:
    server, recorder = _start_real_server()
    first = _connect(server)
    second = _connect(server)
    try:
        assert _wait_until(lambda: recorder.counts[-1:] == [2])

        first.sendall(b"first\r")
        assert _wait_until(lambda: recorder.data == [b"first\r"])
        second.sendall(b"\n")

        assert _wait_until(lambda: recorder.data == [b"first\r", b"\n"])
    finally:
        first.close()
        second.close()
        server.stop()


def test_serial_crlf_broadcast_is_not_normalized() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        assert _wait_until(lambda: recorder.counts[-1:] == [1])

        server.broadcast(b"prompt\r\n")

        assert _recv_exact(client, len(b"prompt\r\n")) == b"prompt\r\n"
    finally:
        client.close()
        server.stop()


def test_each_client_has_independent_incremental_parser_state() -> None:
    server, recorder = _start_real_server()
    first = _connect(server)
    second = _connect(server)
    try:
        assert _wait_until(lambda: recorder.counts[-1:] == [2])

        first.sendall(IAC)
        second.sendall(b"x" + IAC + IAC + b"y")
        assert _wait_until(lambda: recorder.data == [b"x\xffy"])

        first.sendall(IAC)
        assert _wait_until(lambda: recorder.data == [b"x\xffy", b"\xff"])
    finally:
        first.close()
        second.close()
        server.stop()


def test_one_client_disconnect_does_not_stop_other_client() -> None:
    server, recorder = _start_real_server()
    first = _connect(server)
    second = _connect(server)
    try:
        assert _wait_until(lambda: recorder.counts[-1:] == [2])
        first.close()
        assert _wait_until(lambda: recorder.counts[-1:] == [1])
        assert recorder.counts == [1, 2, 1]

        server.broadcast(b"still connected")

        assert _recv_exact(second, len(b"still connected")) == b"still connected"
        assert server.is_listening
    finally:
        second.close()
        server.stop()


def test_one_client_send_failure_does_not_stop_other_client() -> None:
    listener = WrappingListener(FailingSendSocket)
    server = TelnetServer(socket_factory=lambda *_args: listener)
    recorder = CallbackRecorder()
    recorder.start(server)
    failed = _connect(server)
    try:
        assert _wait_until(lambda: recorder.counts[-1:] == [1])
        healthy = _connect(server)
        try:
            assert _wait_until(lambda: recorder.counts[-1:] == [2])

            server.broadcast(b"survivor")

            assert _recv_exact(healthy, len(b"survivor")) == b"survivor"
            assert _wait_until(lambda: recorder.counts[-1:] == [1])
            assert recorder.counts == [1, 2, 1]
            assert server.is_listening
        finally:
            healthy.close()
    finally:
        failed.close()
        server.stop()


def test_one_client_recv_failure_does_not_stop_other_client() -> None:
    listener = WrappingListener(FailingRecvSocket)
    server = TelnetServer(socket_factory=lambda *_args: listener)
    recorder = CallbackRecorder()
    recorder.start(server)
    failed = _connect(server)
    try:
        assert _wait_until(lambda: recorder.counts[-1:] == [1])
        assert isinstance(listener.first_client, FailingRecvSocket)
        assert listener.first_client.recv_started.wait(timeout=1)
        healthy = _connect(server)
        try:
            assert _wait_until(lambda: recorder.counts[-1:] == [2])

            listener.first_client.allow_failure.set()

            assert _wait_until(lambda: recorder.counts[-1:] == [1])
            assert recorder.counts == [1, 2, 1]
            server.broadcast(b"survivor")
            assert _recv_exact(healthy, len(b"survivor")) == b"survivor"
            assert server.is_listening
        finally:
            healthy.close()
    finally:
        failed.close()
        server.stop()


def test_full_client_queue_disconnects_only_slow_client() -> None:
    listener = WrappingListener()
    server = TelnetServer(socket_factory=lambda *_args: listener, client_queue_size=1)
    recorder = CallbackRecorder()
    recorder.start(server)
    slow = _connect(server)
    try:
        assert _wait_until(lambda: recorder.counts[-1:] == [1])
        fast = _connect(server)
        try:
            assert _wait_until(lambda: recorder.counts[-1:] == [2])

            server.broadcast(b"a")
            assert isinstance(listener.first_client, BlockingSendSocket)
            assert listener.first_client.send_started.wait(timeout=1)
            assert _recv_exact(fast, 1) == b"a"

            server.broadcast(b"b")
            assert _recv_exact(fast, 1) == b"b"
            server.broadcast(b"c")

            assert _recv_exact(fast, 1) == b"c"
            assert _wait_until(lambda: recorder.counts[-1:] == [1])
            assert recorder.counts == [1, 2, 1]
            assert server.is_listening

            server.broadcast(b"d")
            assert _recv_exact(fast, 1) == b"d"
        finally:
            fast.close()
    finally:
        slow.close()
        server.stop()


def test_stop_is_idempotent_stops_threads_and_allows_port_reuse() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    assert _wait_until(lambda: recorder.counts[-1:] == [1])
    address = server.bound_address
    assert address is not None

    server.stop()
    server.stop()
    client.close()

    assert recorder.counts == [1, 0]
    assert not server.is_listening
    assert server.bound_address is None
    assert not _server_threads()
    rebound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        rebound.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        rebound.bind(address)
    finally:
        rebound.close()


def test_count_callback_stop_never_starts_client_threads_after_stop_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = TelnetServer(socket_timeout=0.05)
    original_thread_start = threading.Thread.start
    stop_returned = threading.Event()
    client_started_too_late = threading.Event()

    def tracking_thread_start(thread: threading.Thread) -> None:
        if thread.name.startswith("TelnetClient-") and stop_returned.is_set():
            client_started_too_late.set()
        original_thread_start(thread)

    def stop_on_first_client(count: int) -> None:
        if count == 1:
            server.stop()
            stop_returned.set()

    monkeypatch.setattr(threading.Thread, "start", tracking_thread_start)
    server.start(
        TelnetConfig(host="127.0.0.1", port=0),
        lambda _data: None,
        stop_on_first_client,
        lambda _message, _error: None,
    )
    client = _connect(server)
    try:
        assert stop_returned.wait(timeout=1)
        assert _wait_until(lambda: not _server_threads())
        assert not client_started_too_late.is_set()
    finally:
        client.close()
        server.stop()


def test_partial_client_thread_start_failure_rolls_back_and_accept_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = TelnetServer(socket_timeout=0.05)
    recorder = CallbackRecorder()
    original_thread_start = threading.Thread.start
    failure_injected = threading.Event()

    def fail_first_client_recv_start(thread: threading.Thread) -> None:
        if thread.name.startswith("TelnetClient-recv-") and not failure_injected.is_set():
            failure_injected.set()
            raise RuntimeError("cannot start client receive thread")
        original_thread_start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_first_client_recv_start)
    recorder.start(server)
    failed = _connect(server)
    try:
        assert failure_injected.wait(timeout=1)
        assert failed.recv(1) == b""
        assert recorder.counts == []

        healthy = _connect(server)
        try:
            assert _wait_until(lambda: recorder.counts == [1])
            server.broadcast(b"healthy")
            assert _recv_exact(healthy, len(b"healthy")) == b"healthy"
            assert server.is_listening
        finally:
            healthy.close()
    finally:
        failed.close()
        server.stop()


def _start_real_server() -> tuple[TelnetServer, CallbackRecorder]:
    server = TelnetServer(socket_timeout=0.05)
    recorder = CallbackRecorder()
    recorder.start(server)
    assert server.is_listening
    assert server.bound_address is not None
    return server, recorder


def _connect(server: TelnetServer) -> socket.socket:
    address = server.bound_address
    assert address is not None
    client = socket.create_connection(address, timeout=1)
    client.settimeout(1)
    return client


def _recv_exact(client: socket.socket, size: int) -> bytes:
    received = bytearray()
    while len(received) < size:
        chunk = client.recv(size - len(received))
        if not chunk:
            raise AssertionError(f"connection closed after {len(received)} of {size} bytes")
        received.extend(chunk)
    return bytes(received)


def _wait_until(predicate: Callable[[], bool], timeout: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _server_threads() -> list[threading.Thread]:
    return [
        thread
        for thread in threading.enumerate()
        if thread.name.startswith(("TelnetServer-", "TelnetClient-"))
    ]
