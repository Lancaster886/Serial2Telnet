"""Threaded, GUI-independent access to a single serial connection."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

import serial

from serial_telnet_bridge.models import SerialConfig

LOGGER = logging.getLogger(__name__)
SerialFactory = Callable[..., Any]
DataCallback = Callable[[bytes], None]
ErrorCallback = Callable[[str, BaseException], None]
IoErrorState = tuple[Any | None, ErrorCallback | None]
SERIAL_ERRORS = (OSError, serial.SerialException)


class SerialWorker:
    """Own a serial connection and dispatch received byte blocks on a thread."""

    def __init__(
        self,
        serial_factory: SerialFactory = serial.Serial,
        read_size: int = 4096,
        read_timeout: float = 0.1,
    ) -> None:
        if read_size <= 0:
            raise ValueError("read_size must be positive")
        self._serial_factory = serial_factory
        self._read_size = read_size
        self._read_timeout = read_timeout
        self._lifecycle_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._serial: Any | None = None
        self._read_thread: threading.Thread | None = None
        self._on_data: DataCallback | None = None
        self._on_error: ErrorCallback | None = None
        self._error_reported = False

    @property
    def is_open(self) -> bool:
        """Whether the worker currently owns an active serial connection."""
        with self._state_lock:
            return self._serial is not None and not self._stop_event.is_set()

    def open(self, config: SerialConfig, on_data: DataCallback, on_error: ErrorCallback) -> None:
        """Open ``config`` and start the background block-reading thread."""
        serial_kwargs = config.to_serial_kwargs()
        serial_kwargs["timeout"] = self._read_timeout
        serial_kwargs["write_timeout"] = 2.0
        try:
            with self._lifecycle_lock:
                with self._state_lock:
                    if self._serial is not None or self._read_thread is not None:
                        raise RuntimeError("Serial worker is already open")

                connection = self._serial_factory(**serial_kwargs)
                with self._state_lock:
                    self._stop_event.clear()
                    self._serial = connection
                    self._on_data = on_data
                    self._on_error = on_error
                    self._error_reported = False
                    thread = threading.Thread(
                        target=self._read_loop,
                        name="SerialWorker-read",
                        daemon=False,
                    )
                    self._read_thread = thread
                thread.start()
        except SERIAL_ERRORS as error:
            self._notify_error(on_error, "Failed to open serial port", error)
            raise

    def write(self, data: bytes) -> int:
        """Write one complete byte block without interleaving another write."""
        if not data:
            return 0

        write_error: BaseException | None = None
        error_state: IoErrorState | None = None
        with self._write_lock:
            with self._state_lock:
                connection = self._serial
                stopped = self._stop_event.is_set()
            if connection is None or stopped:
                raise RuntimeError("Serial port is not open")
            try:
                return connection.write(data)
            except SERIAL_ERRORS as error:
                write_error = error
                error_state = self._stop_for_io_error()

        self._handle_io_error(
            "Serial write failed",
            write_error,
            prepared_state=error_state,
        )
        raise write_error

    def close(self, join_timeout: float = 2.0) -> None:
        """Stop I/O, close the port to wake reads, and bound the thread join."""
        with self._lifecycle_lock, self._state_lock:
            self._stop_event.set()
            connection = self._serial
            self._serial = None
            thread = self._read_thread
            self._on_data = None
            self._on_error = None

        if connection is not None:
            try:
                connection.close()
            except SERIAL_ERRORS:
                LOGGER.exception("Failed to close serial port")

        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=join_timeout)
            if thread.is_alive():
                LOGGER.warning("Serial read thread did not stop within %.2f seconds", join_timeout)
            else:
                with self._state_lock:
                    if self._read_thread is thread:
                        self._read_thread = None

    def _read_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                with self._state_lock:
                    connection = self._serial
                if connection is None:
                    return
                try:
                    data = connection.read(1)
                    if data:
                        remaining_capacity = self._read_size - len(data)
                        available = min(
                            max(int(connection.in_waiting), 0),
                            remaining_capacity,
                        )
                        if available:
                            data += connection.read(available)
                except SERIAL_ERRORS as error:
                    if not self._stop_event.is_set():
                        self._handle_io_error("Serial read failed", error)
                    return

                if data:
                    with self._state_lock:
                        callback = self._on_data
                    if callback is not None:
                        callback(data)
        except Exception:
            LOGGER.exception("Unexpected exception in serial read thread")
            self._stop_event.set()
        finally:
            with self._state_lock:
                if self._read_thread is threading.current_thread():
                    self._read_thread = None

    def _stop_for_io_error(self) -> IoErrorState | None:
        with self._state_lock:
            if self._stop_event.is_set() or self._error_reported:
                return None
            self._error_reported = True
            self._stop_event.set()
            connection = self._serial
            self._serial = None
            callback = self._on_error
        return connection, callback

    def _handle_io_error(
        self,
        message: str,
        error: BaseException,
        *,
        prepared_state: IoErrorState | None = None,
    ) -> None:
        error_state = prepared_state
        if error_state is None:
            error_state = self._stop_for_io_error()
        if error_state is None:
            return
        connection, callback = error_state

        if connection is not None:
            try:
                connection.close()
            except SERIAL_ERRORS:
                LOGGER.exception("Failed to close serial port after an I/O error")
        if callback is not None:
            self._notify_error(callback, message, error)

    @staticmethod
    def _notify_error(callback: ErrorCallback, message: str, error: BaseException) -> None:
        try:
            callback(message, error)
        except Exception:
            LOGGER.exception("Serial error callback raised an exception")
