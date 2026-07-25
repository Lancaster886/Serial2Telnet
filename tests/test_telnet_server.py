"""Tests for the telnetlib3-backed server boundary."""

from __future__ import annotations

import socket
import struct
import threading
import time
from collections.abc import Callable

import pytest
import telnetlib3

from serial_telnet_bridge.models import TelnetConfig
from serial_telnet_bridge.telnet_server import TelnetServer

IAC = b"\xff"
WILL = b"\xfb"
WONT = b"\xfc"
DO = b"\xfd"
DONT = b"\xfe"
SB = b"\xfa"
SE = b"\xf0"
TTYPE = b"\x18"
NAWS = b"\x1f"
NEW_ENVIRON = b"\x27"


def test_telnet_library_is_available() -> None:
    assert tuple(map(int, telnetlib3.__version__.split(".")[:2])) >= (4, 0)


class CallbackRecorder:
    """Thread-safe callback recorder suitable for polling assertions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.data: list[bytes] = []
        self.counts: list[int] = []
        self.errors: list[tuple[str, BaseException]] = []

    def add_data(self, data: bytes) -> None:
        with self._lock:
            self.data.append(data)

    def add_count(self, count: int) -> None:
        with self._lock:
            self.counts.append(count)

    def add_error(self, message: str, error: BaseException) -> None:
        with self._lock:
            self.errors.append((message, error))

    def start(self, server: TelnetServer) -> None:
        server.start(
            TelnetConfig(host="127.0.0.1", port=0),
            self.add_data,
            self.add_count,
            self.add_error,
        )


@pytest.mark.parametrize("queue_size", [0, -1])
def test_client_queue_size_must_be_positive(queue_size: int) -> None:
    with pytest.raises(ValueError, match="client_queue_size must be positive"):
        TelnetServer(client_queue_size=queue_size)


def test_start_bind_failure_is_synchronous_and_leaves_server_stopped() -> None:
    occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupied.bind(("127.0.0.1", 0))
    occupied.listen()
    address = occupied.getsockname()
    server = TelnetServer()

    try:
        with pytest.raises(OSError):
            server.start(
                TelnetConfig(host=str(address[0]), port=int(address[1])),
                lambda _data: None,
                lambda _count: None,
                lambda _message, _error: None,
            )

        assert not server.is_listening
        assert server.bound_address is None
    finally:
        occupied.close()
        server.stop()


def test_new_client_receives_telnet_negotiation() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        received = _recv_until_iac_command(client)

        assert IAC in received
        assert recorder.data == []
    finally:
        client.close()
        server.stop()


def test_tab_backspace_and_arrow_sequence_reach_serial_callback() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        _complete_basic_telnet_negotiation(client)

        client.sendall(b"\t\x08\x7f\x1b[A")

        assert _wait_until(lambda: recorder.data == [b"\t\x08\x7f\x1b[A"])
    finally:
        client.close()
        server.stop()


def test_iac_negotiation_never_reaches_serial_callback() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        _complete_basic_telnet_negotiation(client)

        client.sendall(IAC + WILL + TTYPE)

        assert _wait_until(lambda: recorder.counts[-1:] == [1])
        assert recorder.data == []
    finally:
        client.close()
        server.stop()


def test_client_crlf_and_crnul_are_normalized_without_changing_tab() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        _complete_basic_telnet_negotiation(client)

        client.sendall(b"pwd\r\n\t")
        client.sendall(b"next\r\x00")

        assert _wait_until(lambda: b"".join(recorder.data) == b"pwd\r\tnext\r")
    finally:
        client.close()
        server.stop()


def test_serial_broadcast_uses_telnet_iac_escaping() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        _complete_basic_telnet_negotiation(client)
        assert _wait_until(lambda: recorder.counts[-1:] == [1])

        server.broadcast(b"a\xffb")

        assert b"a\xff\xffb" in _recv_until_contains(client, b"a\xff\xffb")
        assert recorder.errors == []
    finally:
        client.close()
        server.stop()


def test_one_client_disconnect_does_not_stop_other_client() -> None:
    server, recorder = _start_real_server()
    first = _connect(server)
    second = _connect(server)
    try:
        _complete_basic_telnet_negotiation(first)
        _complete_basic_telnet_negotiation(second)
        assert _wait_until(lambda: recorder.counts[-1:] == [2])

        first.close()
        assert _wait_until(lambda: recorder.counts[-1:] == [1])

        server.broadcast(b"still connected")

        assert b"still connected" in _recv_until_contains(second, b"still connected")
        assert server.is_listening
    finally:
        second.close()
        server.stop()


def test_client_reset_does_not_leave_an_unhandled_task_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server, recorder = _start_real_server()
    reset_client = _connect(server)
    healthy_client = _connect(server)
    try:
        _complete_basic_telnet_negotiation(reset_client)
        _complete_basic_telnet_negotiation(healthy_client)
        assert _wait_until(lambda: recorder.counts[-1:] == [2])

        caplog.set_level("ERROR", logger="asyncio")
        reset_client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        reset_client.close()

        assert _wait_until(lambda: recorder.counts[-1:] == [1])
        server.broadcast(b"survivor")
        assert b"survivor" in _recv_until_contains(healthy_client, b"survivor")
        assert "Task exception was never retrieved" not in caplog.text
    finally:
        healthy_client.close()
        server.stop()


def test_stop_is_idempotent_releases_port_and_stops_loop_thread() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        _complete_basic_telnet_negotiation(client)
        assert _wait_until(lambda: recorder.counts[-1:] == [1])
        address = server.bound_address
        assert address is not None

        server.stop()
        server.stop()

        assert not server.is_listening
        assert server.bound_address is None
        assert recorder.counts[-1:] == [0]
        assert not _server_threads()

        rebound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            rebound.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            rebound.bind(address)
        finally:
            rebound.close()
    finally:
        client.close()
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
    client.settimeout(0.1)
    return client


def _complete_basic_telnet_negotiation(client: socket.socket) -> None:
    """Reply to enough standard commands for telnetlib3 to start its shell."""
    received = bytearray()
    deadline = time.monotonic() + 1.0
    quiet_deadline = time.monotonic() + 0.1

    while time.monotonic() < deadline:
        try:
            chunk = client.recv(512)
        except TimeoutError:
            if time.monotonic() >= quiet_deadline:
                return
            continue
        if not chunk:
            raise AssertionError("server closed during Telnet negotiation")
        received.extend(chunk)
        _reply_to_telnet_commands(client, bytes(received))
        received.clear()
        quiet_deadline = time.monotonic() + 0.1

    raise AssertionError("Telnet negotiation did not become quiet")


def _reply_to_telnet_commands(client: socket.socket, data: bytes) -> None:
    index = 0
    while index < len(data):
        if data[index : index + 1] != IAC:
            index += 1
            continue
        if index + 2 >= len(data):
            return
        command = data[index + 1 : index + 2]
        option = data[index + 2 : index + 3]
        if command == DO:
            if option == NEW_ENVIRON:
                client.sendall(IAC + WONT + option)
            else:
                client.sendall(IAC + WILL + option)
                if option == NAWS:
                    client.sendall(IAC + SB + NAWS + b"\x00P\x00\x18" + IAC + SE)
        elif command == WILL:
            client.sendall(IAC + DO + option)
        elif command == SB:
            end = data.find(IAC + SE, index + 2)
            if end == -1:
                return
            if option == TTYPE and data[index + 3 : index + 4] == b"\x01":
                client.sendall(IAC + SB + TTYPE + b"\x00XTERM" + IAC + SE)
            index = end + 2
            continue
        index += 3


def _recv_until_iac_command(client: socket.socket) -> bytes:
    return _recv_until_contains(client, IAC)


def _recv_until_contains(client: socket.socket, expected: bytes) -> bytes:
    received = bytearray()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and len(received) < 512:
        try:
            chunk = client.recv(512 - len(received))
        except TimeoutError:
            continue
        if not chunk:
            break
        received.extend(chunk)
        if expected in received:
            return bytes(received)
    raise AssertionError(f"did not receive {expected!r}; received {bytes(received)!r}")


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
