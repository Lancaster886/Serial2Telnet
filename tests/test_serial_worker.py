"""Tests for the serial worker's thread and I/O boundaries."""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable

import pytest

from serial_telnet_bridge.models import SerialConfig
from serial_telnet_bridge.serial_worker import SerialWorker


class FakeSerial:
    """Thread-safe serial double driven by queued reads."""

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.read_items: queue.Queue[bytes | BaseException] = queue.Queue()
        self.read_started = threading.Event()
        self.closed = threading.Event()
        self.read_sizes: list[int] = []
        self.writes: list[bytes] = []
        self.write_started = threading.Event()
        self.allow_writes = threading.Event()
        self.write_entries = 0
        self.overlapping_writes = False
        self.write_error: BaseException | None = None
        self._state_lock = threading.Lock()
        self._buffer_lock = threading.Lock()
        self._read_buffer = bytearray()
        self._active_writes = 0

    def read(self, size: int) -> bytes:
        self.read_sizes.append(size)
        self.read_started.set()
        with self._buffer_lock:
            if self._read_buffer:
                return self._take_buffered(size)
        try:
            item = self.read_items.get(timeout=5)
        except queue.Empty:
            return b""
        if isinstance(item, BaseException):
            raise item
        with self._buffer_lock:
            self._read_buffer.extend(item)
            return self._take_buffered(size)

    @property
    def in_waiting(self) -> int:
        with self._buffer_lock:
            return len(self._read_buffer)

    def _take_buffered(self, size: int) -> bytes:
        data = bytes(self._read_buffer[:size])
        del self._read_buffer[:size]
        return data

    def write(self, data: bytes) -> int:
        with self._state_lock:
            self.write_entries += 1
            self._active_writes += 1
            self.overlapping_writes |= self._active_writes > 1
            self.write_started.set()
        try:
            self.allow_writes.wait(timeout=2)
            if self.write_error is not None:
                raise self.write_error
            self.writes.append(data)
            return len(data)
        finally:
            with self._state_lock:
                self._active_writes -= 1

    def close(self) -> None:
        self.closed.set()
        self.read_items.put(b"")


class ContentionTrackingLock:
    """Lock that signals when another thread tries to acquire it while held."""

    def __init__(self) -> None:
        self.contended = threading.Event()
        self._lock = threading.Lock()

    def __enter__(self) -> ContentionTrackingLock:
        if not self._lock.acquire(blocking=False):
            self.contended.set()
            self._lock.acquire()
        return self

    def __exit__(
        self,
        _exc_type: object,
        _exc_value: object,
        _traceback: object,
    ) -> None:
        self._lock.release()


def make_worker(
    *,
    read_size: int = 4096,
) -> tuple[SerialWorker, FakeSerial, list[tuple[str, BaseException]]]:
    serial = FakeSerial()
    errors: list[tuple[str, BaseException]] = []

    def serial_factory(**kwargs: object) -> FakeSerial:
        serial.kwargs = kwargs
        return serial

    worker = SerialWorker(serial_factory=serial_factory, read_size=read_size)
    return worker, serial, errors


def open_worker(
    worker: SerialWorker,
    errors: list[tuple[str, BaseException]],
    on_data: Callable[[bytes], None] | None = None,
) -> None:
    worker.open(
        SerialConfig(port="COM7", baudrate=57600, parity="E"),
        on_data or (lambda _data: None),
        lambda message, error: errors.append((message, error)),
    )


def test_open_uses_config_kwargs_and_default_short_timeout() -> None:
    worker, serial, errors = make_worker()

    open_worker(worker, errors)

    assert serial.kwargs == {
        "port": "COM7",
        "baudrate": 57600,
        "bytesize": 8,
        "stopbits": 1.0,
        "parity": "E",
        "rtscts": False,
        "xonxoff": False,
        "dsrdtr": False,
        "timeout": 0.1,
        "write_timeout": 2.0,
    }
    assert worker.is_open
    worker.close()


def test_read_delivers_available_burst_after_one_blocking_byte() -> None:
    worker, serial, errors = make_worker(read_size=4)
    delivered: list[bytes] = []
    delivered_event = threading.Event()

    open_worker(worker, errors, lambda data: (delivered.append(data), delivered_event.set()))
    serial.read_items.put(b"abc")

    try:
        assert delivered_event.wait(timeout=1)
        assert delivered == [b"abc"]
        assert serial.read_sizes[:2] == [1, 2]
    finally:
        worker.close()


def test_read_caps_immediate_drain_to_configured_read_size() -> None:
    worker, serial, errors = make_worker(read_size=3)
    delivered: list[bytes] = []
    all_delivered = threading.Event()

    def on_data(data: bytes) -> None:
        delivered.append(data)
        if sum(map(len, delivered)) == 4:
            all_delivered.set()

    open_worker(worker, errors, on_data)
    serial.read_items.put(b"abcd")

    try:
        assert all_delivered.wait(timeout=1)
        assert delivered == [b"abc", b"d"]
        assert serial.read_sizes[:3] == [1, 2, 1]
    finally:
        worker.close()


def test_single_byte_is_delivered_before_the_next_blocking_read() -> None:
    worker, serial, errors = make_worker(read_size=4096)
    delivered: list[bytes] = []
    read_sizes_at_callback: list[list[int]] = []
    delivered_event = threading.Event()

    def on_data(data: bytes) -> None:
        delivered.append(data)
        read_sizes_at_callback.append(serial.read_sizes.copy())
        delivered_event.set()

    open_worker(worker, errors, on_data)
    serial.read_items.put(b"x")

    try:
        assert delivered_event.wait(timeout=1)
        assert delivered == [b"x"]
        assert read_sizes_at_callback == [[1]]
    finally:
        worker.close()


@pytest.mark.parametrize("read_size", [0, -1])
def test_read_size_must_be_positive(read_size: int) -> None:
    with pytest.raises(ValueError, match="read_size must be positive"):
        SerialWorker(read_size=read_size)


def test_open_failure_reports_error_and_starts_no_read_thread() -> None:
    open_error = OSError("port unavailable")
    errors: list[tuple[str, BaseException]] = []
    worker = SerialWorker(serial_factory=lambda **_kwargs: (_ for _ in ()).throw(open_error))

    with pytest.raises(OSError, match="port unavailable"):
        open_worker(worker, errors)

    assert errors == [("Failed to open serial port", open_error)]
    assert not worker.is_open
    assert not any(thread.name == "SerialWorker-read" for thread in threading.enumerate())


def test_concurrent_open_calls_create_only_one_connection_and_reader() -> None:
    factory_entered = threading.Event()
    allow_factory = threading.Event()
    factory_calls: list[FakeSerial] = []
    open_errors: list[BaseException] = []
    callback_errors: list[tuple[str, BaseException]] = []

    def serial_factory(**kwargs: object) -> FakeSerial:
        serial = FakeSerial(**kwargs)
        factory_calls.append(serial)
        factory_entered.set()
        allow_factory.wait(timeout=2)
        return serial

    worker = SerialWorker(serial_factory=serial_factory)

    def open_once() -> None:
        try:
            open_worker(worker, callback_errors)
        except BaseException as error:
            open_errors.append(error)

    first = threading.Thread(target=open_once)
    second = threading.Thread(target=open_once)
    first.start()
    assert factory_entered.wait(timeout=1)
    second.start()
    allow_factory.set()
    first.join(timeout=1)
    second.join(timeout=1)

    try:
        assert not first.is_alive()
        assert not second.is_alive()
        assert len(factory_calls) == 1
        assert len(open_errors) == 1
        assert isinstance(open_errors[0], RuntimeError)
        assert sum(thread.name == "SerialWorker-read" for thread in threading.enumerate()) == 1
    finally:
        worker.close()
        for serial in factory_calls:
            serial.close()
        _wait_until(
            lambda: not any(thread.name == "SerialWorker-read" for thread in threading.enumerate())
        )

    assert factory_calls[0].closed.is_set()


def test_close_waits_for_inflight_open_and_closes_created_connection() -> None:
    factory_entered = threading.Event()
    allow_factory = threading.Event()
    close_started = threading.Event()
    close_finished = threading.Event()
    serial = FakeSerial()
    callback_errors: list[tuple[str, BaseException]] = []
    open_errors: list[BaseException] = []

    def serial_factory(**kwargs: object) -> FakeSerial:
        serial.kwargs = kwargs
        factory_entered.set()
        allow_factory.wait(timeout=2)
        return serial

    worker = SerialWorker(serial_factory=serial_factory)

    def run_open() -> None:
        try:
            open_worker(worker, callback_errors)
        except BaseException as error:
            open_errors.append(error)

    def run_close() -> None:
        close_started.set()
        worker.close()
        close_finished.set()

    opener = threading.Thread(target=run_open)
    closer = threading.Thread(target=run_close)
    opener.start()
    assert factory_entered.wait(timeout=1)
    closer.start()
    assert close_started.wait(timeout=1)

    close_finished_while_factory_blocked = close_finished.wait(timeout=0.1)
    allow_factory.set()

    opener.join(timeout=1)
    closer.join(timeout=1)

    try:
        assert not close_finished_while_factory_blocked
        assert not opener.is_alive()
        assert not closer.is_alive()
        assert open_errors == []
        assert callback_errors == []
        assert serial.closed.is_set()
        assert not worker.is_open
        assert not any(thread.name == "SerialWorker-read" for thread in threading.enumerate())
    finally:
        worker.close()
        serial.close()


def test_concurrent_writes_are_each_one_non_interleaved_serial_write() -> None:
    worker, serial, errors = make_worker()
    write_lock = ContentionTrackingLock()
    worker._write_lock = write_lock
    open_worker(worker, errors)
    first = threading.Thread(target=lambda: worker.write(b"first"))
    second = threading.Thread(target=lambda: worker.write(b"second"))

    first.start()
    assert serial.write_started.wait(timeout=1)
    second.start()
    assert write_lock.contended.wait(timeout=1)
    assert serial.write_entries == 1
    serial.allow_writes.set()
    first.join(timeout=1)
    second.join(timeout=1)

    assert not first.is_alive()
    assert not second.is_alive()
    assert serial.writes == [b"first", b"second"]
    assert not serial.overlapping_writes
    worker.close()


def test_empty_write_returns_zero_without_touching_serial() -> None:
    worker, serial, errors = make_worker()
    open_worker(worker, errors)

    assert worker.write(b"") == 0
    assert serial.write_entries == 0
    worker.close()


def test_read_failure_reports_once_and_stops_read_loop() -> None:
    worker, serial, errors = make_worker()
    error_seen = threading.Event()
    open_worker(worker, errors, lambda _data: None)
    read_error = OSError("read lost")
    serial.read_items.put(read_error)

    def error_count() -> bool:
        if errors:
            error_seen.set()
        return error_seen.is_set()

    assert _wait_until(error_count)
    assert errors == [("Serial read failed", read_error)]
    assert _wait_until(lambda: not worker.is_open)
    worker.close()


def test_write_failure_reports_error_once_and_raises() -> None:
    worker, serial, errors = make_worker()
    serial.allow_writes.set()
    open_worker(worker, errors)
    write_error = OSError("write lost")
    serial.write_error = write_error

    with pytest.raises(OSError, match="write lost"):
        worker.write(b"payload")

    assert errors == [("Serial write failed", write_error)]
    worker.close()


def test_write_error_callback_can_reenter_write_without_deadlocking() -> None:
    worker, serial, _errors = make_worker()
    serial.allow_writes.set()
    write_error = OSError("write lost")
    serial.write_error = write_error
    callback_errors: list[tuple[str, BaseException]] = []
    reentrant_errors: list[BaseException] = []
    writer_errors: list[BaseException] = []
    writer_done = threading.Event()

    def on_error(message: str, error: BaseException) -> None:
        callback_errors.append((message, error))
        try:
            worker.write(b"reentrant")
        except BaseException as reentrant_error:
            reentrant_errors.append(reentrant_error)

    worker.open(
        SerialConfig(port="COM7", baudrate=57600, parity="E"),
        lambda _data: None,
        on_error,
    )

    def write_payload() -> None:
        try:
            worker.write(b"payload")
        except BaseException as error:
            writer_errors.append(error)
        finally:
            writer_done.set()

    writer = threading.Thread(target=write_payload, daemon=True)
    writer.start()

    assert writer_done.wait(timeout=0.5)
    assert callback_errors == [("Serial write failed", write_error)]
    assert len(reentrant_errors) == 1
    assert isinstance(reentrant_errors[0], RuntimeError)
    assert str(reentrant_errors[0]) == "Serial port is not open"
    assert writer_errors == [write_error]
    worker.close()


def test_waiting_writer_observes_stopped_state_before_error_callback() -> None:
    worker, serial, _errors = make_worker()
    write_lock = ContentionTrackingLock()
    worker._write_lock = write_lock
    write_error = OSError("write lost")
    serial.write_error = write_error
    handler_entered = threading.Event()
    allow_handler = threading.Event()
    callback_errors: list[tuple[str, BaseException]] = []
    first_errors: list[BaseException] = []
    second_errors: list[BaseException] = []
    first_done = threading.Event()
    second_done = threading.Event()
    original_handle_io_error = worker._handle_io_error

    def paused_handle_io_error(
        message: str,
        error: BaseException,
        **kwargs: object,
    ) -> None:
        handler_entered.set()
        allow_handler.wait(timeout=1)
        original_handle_io_error(message, error, **kwargs)

    worker._handle_io_error = paused_handle_io_error
    worker.open(
        SerialConfig(port="COM7", baudrate=57600, parity="E"),
        lambda _data: None,
        lambda message, error: callback_errors.append((message, error)),
    )

    def write_payload(
        data: bytes,
        errors: list[BaseException],
        done: threading.Event,
    ) -> None:
        try:
            worker.write(data)
        except BaseException as error:
            errors.append(error)
        finally:
            done.set()

    first = threading.Thread(
        target=write_payload,
        args=(b"first", first_errors, first_done),
        daemon=True,
    )
    second = threading.Thread(
        target=write_payload,
        args=(b"second", second_errors, second_done),
        daemon=True,
    )
    first.start()
    assert serial.write_started.wait(timeout=1)
    second.start()
    assert write_lock.contended.wait(timeout=1)

    serial.allow_writes.set()
    handler_was_paused = handler_entered.wait(timeout=1)
    second_stopped_while_paused = second_done.wait(timeout=0.5)
    write_entries_while_paused = serial.write_entries
    allow_handler.set()
    first.join(timeout=1)
    second.join(timeout=1)

    assert handler_was_paused
    assert second_stopped_while_paused
    assert write_entries_while_paused == 1
    assert not first.is_alive()
    assert not second.is_alive()
    assert first_errors == [write_error]
    assert len(second_errors) == 1
    assert isinstance(second_errors[0], RuntimeError)
    assert str(second_errors[0]) == "Serial port is not open"
    assert callback_errors == [("Serial write failed", write_error)]
    worker.close()


def test_close_is_idempotent() -> None:
    worker, serial, errors = make_worker()
    open_worker(worker, errors)

    worker.close()
    worker.close()

    assert serial.closed.is_set()
    assert not worker.is_open


def test_close_wakes_read_thread_and_waits_for_exit() -> None:
    worker, serial, errors = make_worker()
    open_worker(worker, errors)
    assert serial.read_started.wait(timeout=1)

    worker.close()

    assert not any(thread.name == "SerialWorker-read" for thread in threading.enumerate())


def _wait_until(predicate: Callable[[], bool], timeout: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()
