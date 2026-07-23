"""Lifecycle tests for the Qt bridge controller."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from PySide6.QtCore import QThread

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from serial_telnet_bridge.controller import BridgeController
from serial_telnet_bridge.models import BridgeConfig, SerialConfig, ServiceState, TelnetConfig


class FakeSerialWorker:
    def __init__(
        self,
        events: list[str],
        *,
        open_error: BaseException | None = None,
        write_result: int | None = None,
        write_error: BaseException | None = None,
    ) -> None:
        self.events = events
        self.open_error = open_error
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


class FakeTelnetServer:
    def __init__(
        self,
        events: list[str],
        *,
        start_error: BaseException | None = None,
        stop_entered: threading.Event | None = None,
        allow_stop: threading.Event | None = None,
    ) -> None:
        self.events = events
        self.start_error = start_error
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
