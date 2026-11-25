"""Lifecycle tests for the Qt bridge controller."""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from PySide6.QtCore import QThread

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from serial_telnet_bridge.controller import BridgeController
from serial_telnet_bridge.models import BridgeConfig, SerialConfig, ServiceState, TelnetConfig
from serial_telnet_bridge.sessions import SessionHub
from serial_telnet_bridge.telnet_server import TelnetServer


class FakeSerialWorker:
    def __init__(
        self,
        events: list[str],
        *,
        open_error: BaseException | None = None,
        open_data: bytes | None = None,
        write_result: int | None = None,
        write_error: BaseException | None = None,
    ) -> None:
        self.events = events
        self.open_error = open_error
        self.open_data = open_data
        self.write_result = write_result
        self.write_error = write_error
        self.is_open = False
        self.on_data: Callable[[bytes], None] | None = None
        self.on_error: Callable[[str, BaseException], None] | None = None
        self.close_thread_ids: list[int] = []

    def open(
        self,
        config: SerialConfig,
        on_data: Callable[[bytes], None],
        on_error: Callable[[str, BaseException], None],
    ) -> None:
        self.events.append("serial.open")
        if self.open_error is not None:
            raise self.open_error
        self.is_open = True
        self.on_data = on_data
        self.on_error = on_error
        if self.open_data is not None:
            on_data(self.open_data)

    def write(self, data: bytes) -> int:
        self.events.append(f"serial.write:{data!r}")
        if self.write_error is not None:
            raise self.write_error
        return len(data) if self.write_result is None else self.write_result

    def close(self) -> None:
        self.events.append("serial.close")
        self.close_thread_ids.append(threading.get_ident())
        self.is_open = False

    def emit_data(self, data: bytes) -> None:
        assert self.on_data is not None
        self.on_data(data)

    def emit_error(self, message: str, error: BaseException) -> None:
        assert self.on_error is not None
        self.on_error(message, error)


class BlockingFirstWriteSerial(FakeSerialWorker):
    def __init__(
        self,
        events: list[str],
        *,
        first_write_error: BaseException | None = None,
    ) -> None:
        super().__init__(events)
        self.first_write_error = first_write_error
        self.first_write_entered = threading.Event()
        self.allow_first_write = threading.Event()
        self.physical_writes: list[bytes] = []

    def write(self, data: bytes) -> int:
        immutable_data = bytes(data)
        self.events.append(f"serial.write:{immutable_data!r}")
        if immutable_data == b"early":
            self.first_write_entered.set()
            assert self.allow_first_write.wait(timeout=2)
            if self.first_write_error is not None:
                raise self.first_write_error
        self.physical_writes.append(immutable_data)
        return len(immutable_data)


class CloseReleasedBlockingWriteSerial(FakeSerialWorker):
    def __init__(self, events: list[str]) -> None:
        super().__init__(events)
        self.write_entered = threading.Event()
        self.close_released_write = threading.Event()
        self.allow_write_to_return = threading.Event()

    def write(self, data: bytes) -> int:
        immutable_data = bytes(data)
        self.events.append(f"serial.write:{immutable_data!r}")
        self.write_entered.set()
        assert self.close_released_write.wait(timeout=2)
        assert self.allow_write_to_return.wait(timeout=2)
        return len(immutable_data)

    def close(self) -> None:
        super().close()
        self.close_released_write.set()


class FakeTelnetServer:
    def __init__(
        self,
        events: list[str],
        *,
        start_error: BaseException | None = None,
        start_error_after_callbacks: BaseException | None = None,
        start_client_data: bytes | None = None,
        start_client_count: int | None = None,
        after_start_callbacks: Callable[[], None] | None = None,
        stop_entered: threading.Event | None = None,
        allow_stop: threading.Event | None = None,
    ) -> None:
        self.events = events
        self.start_error = start_error
        self.start_error_after_callbacks = start_error_after_callbacks
        self.start_client_data = start_client_data
        self.start_client_count = start_client_count
        self.after_start_callbacks = after_start_callbacks
        self.stop_entered = stop_entered
        self.allow_stop = allow_stop
        self.is_listening = False
        self.bound_address: tuple[str, int] | None = None
        self.on_client_data: Callable[[bytes], None] | None = None
        self.on_client_count: Callable[[int], None] | None = None
        self.on_error: Callable[[str, BaseException], None] | None = None
        self.stop_thread_ids: list[int] = []

    def start(
        self,
        config: TelnetConfig,
        on_client_data: Callable[[bytes], None],
        on_client_count: Callable[[int], None],
        on_error: Callable[[str, BaseException], None],
    ) -> None:
        self.events.append("telnet.start")
        if self.start_error is not None:
            raise self.start_error
        self.is_listening = True
        self.bound_address = (config.host, 47000 if config.port == 0 else config.port)
        self.on_client_data = on_client_data
        self.on_client_count = on_client_count
        self.on_error = on_error
        if self.start_client_count is not None:
            on_client_count(self.start_client_count)
        if self.start_client_data is not None:
            on_client_data(self.start_client_data)
        if self.after_start_callbacks is not None:
            self.after_start_callbacks()
        if self.start_error_after_callbacks is not None:
            raise self.start_error_after_callbacks

    def broadcast(self, data: bytes) -> None:
        self.events.append(f"telnet.broadcast:{data!r}")

    def stop(self) -> None:
        self.events.append("telnet.stop")
        self.stop_thread_ids.append(threading.get_ident())
        if self.stop_entered is not None:
            self.stop_entered.set()
        if self.allow_stop is not None:
            assert self.allow_stop.wait(timeout=2)
        self.is_listening = False

    def emit_client_data(self, data: bytes) -> None:
        assert self.on_client_data is not None
        self.on_client_data(data)

    def emit_client_count(self, count: int) -> None:
        assert self.on_client_count is not None
        self.on_client_count(count)

    def emit_error(self, message: str, error: BaseException) -> None:
        assert self.on_error is not None
        self.on_error(message, error)


@pytest.fixture
def config() -> BridgeConfig:
    return BridgeConfig(
        serial=SerialConfig(port="COM7", baudrate=115200),
        telnet=TelnetConfig(host="127.0.0.1", port=7000),
    )


def make_controller(
    serial: FakeSerialWorker,
    server: FakeTelnetServer,
) -> BridgeController:
    return BridgeController(lambda: serial, lambda: server)


def stop_and_wait(qtbot: Any, controller: BridgeController) -> None:
    with qtbot.waitSignal(controller.stop_finished, timeout=2000):
        controller.request_stop()


def test_mcp_shares_rx_tx_and_keeps_telnet_alive_after_detach(qtbot, config):
    events = []
    serial = FakeSerialWorker(events, open_data=b"boot\n")
    server = FakeTelnetServer(events)
    hub = SessionHub()
    controller = BridgeController(lambda: serial, lambda: server, session_hub=hub)
    controller.start(config)
    try:
        session = hub.attach("COM7")["session_id"]
        assert hub.read(session, tail_lines=1)["output"] == "boot\n"
        serial.emit_data(b"ready>")
        assert hub.read(session)["output"] == "ready>"
        assert "telnet.broadcast:b'ready>'" in events
        assert hub.send(session, "help", newline="cr")["bytes_written"] == 5
        assert "serial.write:b'help\\r'" in events
        assert controller._tx_bytes == 5
        hub.detach(session)
        assert serial.is_open
        assert server.is_listening
        server.emit_client_data(b"human\r")
        assert "serial.write:b'human\\r'" in events
    finally:
        stop_and_wait(qtbot, controller)


def test_old_mcp_session_cannot_write_after_bridge_restart(qtbot, config):
    events = []
    serial = FakeSerialWorker(events)
    server = FakeTelnetServer(events)
    hub = SessionHub()
    controller = BridgeController(lambda: serial, lambda: server, session_hub=hub)
    controller.start(config)
    old = hub.attach("COM7")["session_id"]
    stop_and_wait(qtbot, controller)
    controller.start(config)
    try:
        assert hub.send(old, "wrong")["completion_reason"] == "disconnected"
        new = hub.attach("COM7")["session_id"]
        assert hub.send(new, "right")["bytes_written"] == 5
        assert not any("wrong" in event for event in events)
    finally:
        stop_and_wait(qtbot, controller)


def loopback_config(port: int = 0) -> BridgeConfig:
    return BridgeConfig(
        serial=SerialConfig(port="FAKE", baudrate=115200),
        telnet=TelnetConfig(host="127.0.0.1", port=port),
    )


def recv_exact(client: socket.socket, size: int) -> bytes:
    received = bytearray()
    while len(received) < size:
        chunk = client.recv(size - len(received))
        if not chunk:
            break
        received.extend(chunk)
    return bytes(received)


def complete_telnet_negotiation(client: socket.socket) -> None:
    """Reply to the standard server commands needed before application I/O."""
    iac = b"\xff"
    will = b"\xfb"
    wont = b"\xfc"
    do = b"\xfd"
    sb = b"\xfa"
    se = b"\xf0"
    ttype = b"\x18"
    naws = b"\x1f"
    new_environ = b"\x27"
    deadline = time.monotonic() + 1.0
    quiet_deadline = time.monotonic() + 0.1

    while time.monotonic() < deadline:
        try:
            data = client.recv(512)
        except TimeoutError:
            if time.monotonic() >= quiet_deadline:
                return
            continue
        if not data:
            raise AssertionError("Telnet server closed during negotiation")

        index = 0
        while index < len(data):
            if data[index : index + 1] != iac or index + 2 >= len(data):
                index += 1
                continue
            command = data[index + 1 : index + 2]
            option = data[index + 2 : index + 3]
            if command == do:
                if option == new_environ:
                    client.sendall(iac + wont + option)
                else:
                    client.sendall(iac + will + option)
                    if option == naws:
                        client.sendall(iac + sb + naws + b"\x00P\x00\x18" + iac + se)
            elif command == will:
                client.sendall(iac + do + option)
            elif command == sb:
                end = data.find(iac + se, index + 2)
                if end == -1:
                    break
                if option == ttype and data[index + 3 : index + 4] == b"\x01":
                    client.sendall(iac + sb + ttype + b"\x00XTERM" + iac + se)
                index = end + 2
                continue
            index += 3
        quiet_deadline = time.monotonic() + 0.1

    raise AssertionError("Telnet negotiation did not become quiet")


def test_internal_cross_thread_signals_only_carry_immutable_values() -> None:
    events: list[str] = []
    controller = make_controller(FakeSerialWorker(events), FakeTelnetServer(events))
    meta_object = controller.metaObject()
    internal_signal_types: list[list[str]] = []

    for index in range(meta_object.methodOffset(), meta_object.methodCount()):
        method = meta_object.method(index)
        if bytes(method.name()).decode().startswith("_") and method.methodType().name == "Signal":
            internal_signal_types.append(
                [bytes(value).decode() for value in method.parameterTypes()]
            )

    assert internal_signal_types
    assert all("PyObject" not in parameter_types for parameter_types in internal_signal_types)


def test_start_opens_serial_before_telnet_and_emits_running_state(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events)
    server = FakeTelnetServer(events)
    controller = make_controller(serial, server)
    states: list[tuple[ServiceState, str]] = []
    runtimes: list[tuple[str, str, str]] = []
    controller.state_changed.connect(lambda state, reason: states.append((state, reason)))
    controller.runtime_changed.connect(
        lambda serial_name, endpoint, command: runtimes.append((serial_name, endpoint, command))
    )

    controller.start(config)

    assert controller.state is ServiceState.RUNNING
    assert events == ["serial.open", "telnet.start"]
    assert [state for state, _reason in states] == [
        ServiceState.STARTING,
        ServiceState.RUNNING,
    ]
    assert all(reason for _state, reason in states)
    assert runtimes == [("COM7", "127.0.0.1:7000", "telnet 127.0.0.1 7000")]
    stop_and_wait(qtbot, controller)


def test_stop_requested_by_starting_receiver_rolls_back_opened_resources(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events)
    server = FakeTelnetServer(events)
    controller = make_controller(serial, server)
    states: list[ServiceState] = []

    def stop_during_start(state: ServiceState, _reason: str) -> None:
        states.append(state)
        if state is ServiceState.STARTING:
            controller.request_stop()

    controller.state_changed.connect(stop_during_start)

    controller.start(config)
    qtbot.waitUntil(lambda: controller.state is ServiceState.STOPPED, timeout=2000)

    assert states == [
        ServiceState.STARTING,
        ServiceState.STOPPING,
        ServiceState.STOPPED,
    ]
    assert not serial.is_open
    assert not server.is_listening
    assert events[-2:] == ["telnet.stop", "serial.close"]


def test_serial_open_failure_does_not_start_telnet_and_ends_error(
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events, open_error=OSError("device detail"))
    server = FakeTelnetServer(events)
    controller = make_controller(serial, server)
    errors: list[str] = []
    states: list[ServiceState] = []
    controller.error_occurred.connect(errors.append)
    controller.state_changed.connect(lambda state, _reason: states.append(state))

    controller.start(config)

    assert events == ["serial.open", "serial.close"]
    assert controller.state is ServiceState.ERROR
    assert not serial.is_open
    assert not server.is_listening
    assert states == [ServiceState.STARTING, ServiceState.ERROR]
    assert errors == ["无法打开串口 COM7。"]
    assert "device detail" not in errors[0]


def test_telnet_bind_failure_rolls_back_in_stop_order_and_uses_safe_message(
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events)
    server = FakeTelnetServer(events, start_error=OSError(10048, "private detail"))
    controller = make_controller(serial, server)
    errors: list[str] = []
    controller.error_occurred.connect(errors.append)

    controller.start(config)

    assert events == ["serial.open", "telnet.start", "telnet.stop", "serial.close"]
    assert controller.state is ServiceState.ERROR
    assert not serial.is_open
    assert not server.is_listening
    assert errors == ["无法监听 127.0.0.1:7000，端口可能已被占用。"]
    assert "private detail" not in errors[0]


def test_start_while_running_is_rejected_without_recreating_resources(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events)
    server = FakeTelnetServer(events)
    controller = make_controller(serial, server)
    errors: list[str] = []
    controller.error_occurred.connect(errors.append)
    controller.start(config)

    controller.start(config)

    assert controller.state is ServiceState.RUNNING
    assert events == ["serial.open", "telnet.start"]
    assert errors == ["服务正在运行，无法重复启动。"]
    stop_and_wait(qtbot, controller)


def test_request_stop_is_nonblocking_idempotent_and_cleans_up_in_background(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    stop_entered = threading.Event()
    allow_stop = threading.Event()
    serial = FakeSerialWorker(events)
    server = FakeTelnetServer(events, stop_entered=stop_entered, allow_stop=allow_stop)
    controller = make_controller(serial, server)
    controller.start(config)
    main_thread_id = threading.get_ident()
    states: list[ServiceState] = []
    controller.state_changed.connect(lambda state, _reason: states.append(state))

    started_at = time.monotonic()
    controller.request_stop()
    elapsed = time.monotonic() - started_at
    controller.request_stop()

    assert elapsed < 0.1
    assert controller.state is ServiceState.STOPPING
    assert stop_entered.wait(timeout=1)
    assert events.count("telnet.stop") == 1
    allow_stop.set()
    qtbot.waitUntil(lambda: controller.state is ServiceState.STOPPED, timeout=2000)

    assert events[-2:] == ["telnet.stop", "serial.close"]
    assert server.stop_thread_ids == serial.close_thread_ids
    assert server.stop_thread_ids[0] != main_thread_id
    assert states == [ServiceState.STOPPING, ServiceState.STOPPED]


@pytest.mark.parametrize("source", ["serial", "telnet"])
def test_runtime_error_schedules_full_stop_with_safe_error_on_gui_thread(
    qtbot: Any,
    config: BridgeConfig,
    source: str,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events)
    server = FakeTelnetServer(events)
    controller = make_controller(serial, server)
    controller.start(config)
    errors: list[tuple[str, int]] = []
    controller.error_occurred.connect(
        lambda message: errors.append((message, threading.get_ident()))
    )
    callback_thread_id: list[int] = []

    def report_error() -> None:
        callback_thread_id.append(threading.get_ident())
        error = RuntimeError("sensitive traceback detail")
        if source == "serial":
            serial.emit_error("Serial read failed", error)
        else:
            server.emit_error("Telnet accept failed", error)

    reporter = threading.Thread(target=report_error)
    reporter.start()
    reporter.join(timeout=1)
    qtbot.waitUntil(lambda: controller.state is ServiceState.STOPPED, timeout=2000)

    assert events[-2:] == ["telnet.stop", "serial.close"]
    assert len(errors) == 1
    assert "sensitive traceback detail" not in errors[0][0]
    assert errors[0][1] == threading.get_ident()
    assert errors[0][1] != callback_thread_id[0]


def test_serial_and_client_callbacks_forward_bytes_and_exact_counters(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events, write_result=2)
    server = FakeTelnetServer(events)
    controller = make_controller(serial, server)
    serial_signals: list[bytes] = []
    counters: list[tuple[int, int]] = []
    client_counts: list[int] = []
    controller.serial_data.connect(
        lambda data: (events.append(f"signal.serial:{data!r}"), serial_signals.append(data))
    )
    controller.counters_changed.connect(lambda rx, tx: counters.append((rx, tx)))
    controller.client_count_changed.connect(client_counts.append)
    controller.start(config)

    serial.emit_data(b"\x00abc\xff")
    server.emit_client_data(b"four")
    server.emit_client_count(3)

    assert serial_signals == [b"\x00abc\xff"]
    assert events.index("signal.serial:b'\\x00abc\\xff'") < events.index(
        "telnet.broadcast:b'\\x00abc\\xff'"
    )
    assert counters == [(0, 0), (5, 0), (5, 2)]
    assert client_counts == [3]
    stop_and_wait(qtbot, controller)


def test_start_clears_counters_before_serial_open_callback_and_preserves_rx(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events, open_data=b"early")
    server = FakeTelnetServer(events)
    controller = make_controller(serial, server)
    serial_signals: list[bytes] = []
    counters: list[tuple[int, int]] = []
    controller.serial_data.connect(serial_signals.append)
    controller.counters_changed.connect(lambda rx, tx: counters.append((rx, tx)))

    controller.start(config)

    assert controller.state is ServiceState.RUNNING
    assert serial_signals == [b"early"]
    assert counters == [(0, 0), (5, 0)]
    stop_and_wait(qtbot, controller)


def test_start_caches_synchronous_telnet_callbacks_until_running(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events)
    server = FakeTelnetServer(
        events,
        start_client_count=2,
        start_client_data=b"early-client",
    )
    controller = make_controller(serial, server)
    counters: list[tuple[int, int]] = []
    client_counts: list[int] = []
    controller.counters_changed.connect(lambda rx, tx: counters.append((rx, tx)))
    controller.client_count_changed.connect(client_counts.append)

    controller.start(config)
    qtbot.waitUntil(lambda: controller.state is ServiceState.RUNNING, timeout=1000)
    qtbot.waitUntil(lambda: client_counts == [2], timeout=1000)

    assert serial.events.count("serial.write:b'early-client'") == 1
    assert counters == [(0, 0), (0, 12)]
    assert client_counts == [2]
    stop_and_wait(qtbot, controller)


def test_startup_drain_preserves_early_then_late_physical_serial_order(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = BlockingFirstWriteSerial(events)
    server = FakeTelnetServer(events, start_client_data=b"early")
    controller = make_controller(serial, server)
    start_returned = threading.Event()

    start_thread = threading.Thread(
        target=lambda: (controller.start(config), start_returned.set()),
    )
    start_thread.start()
    try:
        assert serial.first_write_entered.wait(timeout=1)

        server.emit_client_data(b"late")
        serial.allow_first_write.set()
        start_thread.join(timeout=1)
        qtbot.waitUntil(lambda: controller.state is ServiceState.RUNNING, timeout=1000)

        assert start_returned.is_set()
        assert serial.physical_writes == [b"early", b"late"]
    finally:
        serial.allow_first_write.set()
        start_thread.join(timeout=1)
        if controller.state in (ServiceState.STARTING, ServiceState.RUNNING):
            stop_and_wait(qtbot, controller)


def test_start_returns_without_waiting_for_startup_buffered_serial_write(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = BlockingFirstWriteSerial(events)
    server = FakeTelnetServer(events, start_client_data=b"early")
    controller = make_controller(serial, server)
    start_returned = threading.Event()
    start_thread = threading.Thread(
        target=lambda: (controller.start(config), start_returned.set()),
    )

    start_thread.start()
    try:
        assert serial.first_write_entered.wait(timeout=1)
        assert start_returned.wait(timeout=0.1)
    finally:
        serial.allow_first_write.set()
        start_thread.join(timeout=1)
        qtbot.waitUntil(
            lambda: controller.state is not ServiceState.STARTING,
            timeout=1000,
        )
        if controller.state is ServiceState.RUNNING:
            stop_and_wait(qtbot, controller)


def test_stop_during_startup_drain_discards_later_pending_data(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = BlockingFirstWriteSerial(events)
    server = FakeTelnetServer(events, start_client_data=b"early")
    controller = make_controller(serial, server)

    controller.start(config)
    assert serial.first_write_entered.wait(timeout=1)
    server.emit_client_data(b"late")

    controller.request_stop()
    serial.allow_first_write.set()
    qtbot.waitUntil(lambda: controller.state is ServiceState.STOPPED, timeout=1000)
    qtbot.waitUntil(lambda: serial.physical_writes == [b"early"], timeout=1000)

    assert "serial.write:b'late'" not in events


def test_stop_finishes_only_after_close_releases_and_startup_drain_exits(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = CloseReleasedBlockingWriteSerial(events)
    server = FakeTelnetServer(events, start_client_data=b"early")
    controller = make_controller(serial, server)
    stop_finished: list[bool] = []
    controller.stop_finished.connect(lambda: stop_finished.append(True))

    controller.start(config)
    assert serial.write_entered.wait(timeout=1)
    drain_thread = controller._startup_drain_thread
    assert drain_thread is not None

    try:
        controller.request_stop()
        qtbot.waitUntil(serial.close_released_write.is_set, timeout=1000)
        qtbot.wait(100)

        assert controller.state is ServiceState.STOPPING
        assert stop_finished == []
        assert drain_thread.is_alive()

        serial.allow_write_to_return.set()
        qtbot.waitUntil(lambda: controller.state is ServiceState.STOPPED, timeout=1000)

        assert stop_finished == [True]
        assert not drain_thread.is_alive()
    finally:
        serial.allow_write_to_return.set()


def test_error_during_startup_drain_discards_later_pending_data(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = BlockingFirstWriteSerial(
        events,
        first_write_error=OSError("injected write failure"),
    )
    server = FakeTelnetServer(events, start_client_data=b"early")
    controller = make_controller(serial, server)

    controller.start(config)
    assert serial.first_write_entered.wait(timeout=1)
    server.emit_client_data(b"late")

    serial.allow_first_write.set()
    qtbot.waitUntil(lambda: controller.state is ServiceState.STOPPED, timeout=1000)

    assert serial.physical_writes == []
    assert "serial.write:b'late'" not in events


def test_newer_running_client_count_is_not_overwritten_by_startup_snapshot(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = BlockingFirstWriteSerial(events)
    server = FakeTelnetServer(
        events,
        start_client_count=1,
        start_client_data=b"early",
    )
    controller = make_controller(serial, server)
    client_counts: list[int] = []
    controller.client_count_changed.connect(client_counts.append)

    controller.start(config)
    assert serial.first_write_entered.wait(timeout=1)
    drain_thread = controller._startup_drain_thread
    assert drain_thread is not None

    try:
        serial.allow_first_write.set()
        deadline = time.monotonic() + 1
        while drain_thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.001)
        assert not drain_thread.is_alive()
        assert controller.state is ServiceState.RUNNING

        server.emit_client_count(2)
        qtbot.waitUntil(lambda: bool(client_counts) and client_counts[-1] == 2, timeout=1000)
        qtbot.wait(50)

        assert client_counts[-1] == 2
        assert client_counts != [2, 1]
    finally:
        serial.allow_first_write.set()
        if controller.state is ServiceState.RUNNING:
            stop_and_wait(qtbot, controller)


def test_start_discards_buffered_client_data_when_telnet_start_fails(
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events)
    server = FakeTelnetServer(
        events,
        start_client_data=b"must-not-write",
        start_client_count=1,
        start_error_after_callbacks=OSError("late bind failure"),
    )
    controller = make_controller(serial, server)
    counters: list[tuple[int, int]] = []
    client_counts: list[int] = []
    controller.counters_changed.connect(lambda rx, tx: counters.append((rx, tx)))
    controller.client_count_changed.connect(client_counts.append)

    controller.start(config)

    assert controller.state is ServiceState.ERROR
    assert not any(event.startswith("serial.write:") for event in events)
    assert events[-2:] == ["telnet.stop", "serial.close"]
    assert counters == [(0, 0)]
    assert client_counts == []


def test_start_discards_buffered_client_data_when_start_is_cancelled(
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events)
    server = FakeTelnetServer(
        events,
        start_client_data=b"must-not-write",
        start_client_count=1,
    )
    controller = make_controller(serial, server)
    server.after_start_callbacks = controller.request_stop
    client_counts: list[int] = []
    controller.client_count_changed.connect(client_counts.append)

    controller.start(config)

    assert controller.state is ServiceState.STOPPED
    assert not any(event.startswith("serial.write:") for event in events)
    assert events[-2:] == ["telnet.stop", "serial.close"]
    assert client_counts == [0]


def test_data_callbacks_from_worker_thread_emit_gui_signals_in_controller_thread(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events, write_result=2)
    server = FakeTelnetServer(events)
    controller = make_controller(serial, server)
    controller.start(config)
    serial_signals: list[tuple[bytes, QThread]] = []
    counters: list[tuple[int, int, QThread]] = []
    client_counts: list[tuple[int, QThread]] = []
    controller.serial_data.connect(
        lambda data: serial_signals.append((data, QThread.currentThread()))
    )
    controller.counters_changed.connect(
        lambda rx, tx: counters.append((rx, tx, QThread.currentThread()))
    )
    controller.client_count_changed.connect(
        lambda count: client_counts.append((count, QThread.currentThread()))
    )
    callback_thread_ids: list[int] = []

    def emit_callbacks() -> None:
        callback_thread_ids.append(threading.get_ident())
        serial.emit_data(b"\x00abc\xff")
        server.emit_client_data(b"four")
        server.emit_client_count(3)

    worker = threading.Thread(target=emit_callbacks)
    worker.start()
    worker.join(timeout=1)
    qtbot.waitUntil(
        lambda: len(serial_signals) == 1 and len(counters) == 2 and len(client_counts) == 1,
        timeout=2000,
    )

    assert serial_signals == [(b"\x00abc\xff", controller.thread())]
    assert counters == [
        (5, 0, controller.thread()),
        (5, 2, controller.thread()),
    ]
    assert client_counts == [(3, controller.thread())]
    assert callback_thread_ids == [worker.ident]
    assert worker.ident != threading.get_ident()
    stop_and_wait(qtbot, controller)


def test_unsuccessful_serial_write_does_not_increment_tx_and_stops_service(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events, write_error=OSError("write detail"))
    server = FakeTelnetServer(events)
    controller = make_controller(serial, server)
    counters: list[tuple[int, int]] = []
    controller.counters_changed.connect(lambda rx, tx: counters.append((rx, tx)))
    controller.start(config)

    server.emit_client_data(b"payload")
    qtbot.waitUntil(lambda: controller.state is ServiceState.STOPPED, timeout=2000)

    assert counters == [(0, 0)]


def test_successful_restart_resets_counters_but_stop_does_not(
    qtbot: Any,
    config: BridgeConfig,
) -> None:
    events: list[str] = []
    first_serial = FakeSerialWorker(events)
    second_serial = FakeSerialWorker(events)
    first_server = FakeTelnetServer(events)
    second_server = FakeTelnetServer(events)
    serial_queue = [first_serial, second_serial]
    server_queue = [first_server, second_server]
    controller = BridgeController(
        lambda: serial_queue.pop(0),
        lambda: server_queue.pop(0),
    )
    counters: list[tuple[int, int]] = []
    controller.counters_changed.connect(lambda rx, tx: counters.append((rx, tx)))
    controller.start(config)
    first_serial.emit_data(b"123")
    first_server.emit_client_data(b"45")

    stop_and_wait(qtbot, controller)
    assert counters[-1] == (3, 2)

    controller.start(config)

    assert controller.state is ServiceState.RUNNING
    assert counters[-1] == (0, 0)
    stop_and_wait(qtbot, controller)


def test_loopback_occupied_port_rolls_back_serial_and_listener() -> None:
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen()
    occupied_port = int(blocker.getsockname()[1])
    events: list[str] = []
    serial = FakeSerialWorker(events)
    server = TelnetServer(socket_timeout=0.05)
    controller = BridgeController(lambda: serial, lambda: server)

    try:
        controller.start(loopback_config(occupied_port))

        assert controller.state is ServiceState.ERROR
        assert not serial.is_open
        assert not server.is_listening
        assert events == ["serial.open", "serial.close"]
    finally:
        blocker.close()


def test_loopback_serial_runtime_error_stops_and_allows_port_rebind(
    qtbot: Any,
) -> None:
    events: list[str] = []
    first_serial = FakeSerialWorker(events)
    second_serial = FakeSerialWorker(events)
    first_server = TelnetServer(socket_timeout=0.05)
    second_server = TelnetServer(socket_timeout=0.05)
    serials = [first_serial, second_serial]
    servers = [first_server, second_server]
    controller = BridgeController(
        lambda: serials.pop(0),
        lambda: servers.pop(0),
    )

    controller.start(loopback_config())
    assert controller.state is ServiceState.RUNNING
    first_address = first_server.bound_address
    assert first_address is not None
    port = first_address[1]

    first_serial.emit_error("Serial read failed", OSError("injected"))
    qtbot.waitUntil(lambda: controller.state is ServiceState.STOPPED, timeout=2000)

    controller.start(loopback_config(port))

    assert controller.state is ServiceState.RUNNING
    assert second_server.bound_address == ("127.0.0.1", port)
    stop_and_wait(qtbot, controller)


def test_loopback_two_clients_bridge_broadcast_disconnect_and_stop(
    qtbot: Any,
) -> None:
    events: list[str] = []
    serial = FakeSerialWorker(events)
    server = TelnetServer(socket_timeout=0.05)
    controller = BridgeController(lambda: serial, lambda: server)
    client_counts: list[int] = []
    counters: list[tuple[int, int]] = []
    controller.client_count_changed.connect(client_counts.append)
    controller.counters_changed.connect(lambda rx, tx: counters.append((rx, tx)))
    first_client: socket.socket | None = None
    second_client: socket.socket | None = None

    try:
        controller.start(loopback_config())
        address = server.bound_address
        assert address is not None
        first_client = socket.create_connection(address, timeout=1)
        second_client = socket.create_connection(address, timeout=1)
        first_client.settimeout(1)
        second_client.settimeout(1)
        complete_telnet_negotiation(first_client)
        complete_telnet_negotiation(second_client)
        qtbot.waitUntil(
            lambda: bool(client_counts) and client_counts[-1] == 2,
            timeout=2000,
        )

        first_client.sendall(b"client-data")
        qtbot.waitUntil(
            lambda: events.count("serial.write:b'client-data'") == 1,
            timeout=2000,
        )

        serial.emit_data(b"serial-data")
        assert recv_exact(first_client, len(b"serial-data")) == b"serial-data"
        assert recv_exact(second_client, len(b"serial-data")) == b"serial-data"

        first_client.close()
        first_client = None
        qtbot.waitUntil(
            lambda: bool(client_counts) and client_counts[-1] == 1,
            timeout=2000,
        )

        stop_and_wait(qtbot, controller)

        assert client_counts[-1] == 0
        assert counters[-1] == (len(b"serial-data"), len(b"client-data"))
        assert not serial.is_open
        assert not server.is_listening
        assert second_client.recv(1) == b""
    finally:
        if controller.state in (ServiceState.STARTING, ServiceState.RUNNING):
            stop_and_wait(qtbot, controller)
        if first_client is not None:
            first_client.close()
        if second_client is not None:
            second_client.close()


def test_simultaneous_bridges_route_only_to_their_own_device_and_client(qtbot) -> None:
    left, right = FakeSerialWorker([]), FakeSerialWorker([])
    left_server, right_server = TelnetServer(), TelnetServer()
    a = BridgeController(lambda: left, lambda: left_server)
    b = BridgeController(lambda: right, lambda: right_server)
    counts_a, counts_b = [], []
    a.client_count_changed.connect(counts_a.append)
    b.client_count_changed.connect(counts_b.append)
    try:
        a.start(loopback_config())
        b.start(loopback_config())
        with (
            socket.create_connection(left_server.bound_address, timeout=2) as ca,
            socket.create_connection(right_server.bound_address, timeout=2) as cb,
        ):
            complete_telnet_negotiation(ca)
            complete_telnet_negotiation(cb)
            qtbot.waitUntil(lambda: counts_a == counts_b == [1])
            ca.sendall(b"A")
            cb.sendall(b"B")
            qtbot.waitUntil(lambda: "serial.write:b'A'" in left.events)
            qtbot.waitUntil(lambda: "serial.write:b'B'" in right.events)
            assert "serial.write:b'A'" not in right.events
            assert "serial.write:b'B'" not in left.events
            left.emit_data(b"1")
            right.emit_data(b"2")
            assert recv_exact(ca, 1) == b"1" and recv_exact(cb, 1) == b"2"
            stop_and_wait(qtbot, a)
            right.emit_data(b"3")
            assert recv_exact(cb, 1) == b"3"
    finally:
        for controller in (a, b):
            if controller.state is ServiceState.RUNNING:
                stop_and_wait(qtbot, controller)
