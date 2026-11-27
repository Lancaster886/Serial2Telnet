"""Qt coordinator for the serial-to-Telnet bridge lifecycle."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from PySide6.QtCore import QObject, Qt, Signal, Slot

from .models import BridgeConfig, ServiceState, TelnetConfig
from .serial_worker import SerialWorker
from .sessions import Channel, SessionHub
from .telnet_server import TelnetServer

LOGGER = logging.getLogger(__name__)
STARTUP_DRAIN_JOIN_TIMEOUT = 1.0

SerialWorkerFactory = Callable[[], SerialWorker]
TelnetServerFactory = Callable[[], TelnetServer]


class BridgeController(QObject):
    """Own bridge resources and expose thread-safe lifecycle signals to the GUI."""

    state_changed = Signal(object, str)
    serial_data = Signal(bytes)
    counters_changed = Signal(int, int)
    client_count_changed = Signal(int)
    runtime_changed = Signal(str, str, str)
    error_occurred = Signal(str)
    stop_finished = Signal()

    _runtime_error_signal = Signal(int, str)
    _cleanup_finished_signal = Signal(int, str)
    _counters_refresh_signal = Signal(int, int, int)
    _client_count_refresh_signal = Signal(int, int, int)
    _startup_drained_signal = Signal(int, str, str, str)

    def __init__(
        self,
        serial_worker_factory: SerialWorkerFactory = SerialWorker,
        telnet_server_factory: TelnetServerFactory = TelnetServer,
        session_hub: SessionHub | None = None,
    ) -> None:
        super().__init__()
        self._serial_worker_factory = serial_worker_factory
        self._telnet_server_factory = telnet_server_factory
        self._lock = threading.RLock()
        self._session_hub = session_hub
        self._channel: Channel | None = None
        self._state = ServiceState.STOPPED
        self._generation = 0
        self._serial_worker: SerialWorker | None = None
        self._telnet_server: TelnetServer | None = None
        self._cleanup_thread: threading.Thread | None = None
        self._startup_drain_thread: threading.Thread | None = None
        self._rx_bytes = 0
        self._tx_bytes = 0
        self._published_rx_bytes = 0
        self._published_tx_bytes = 0
        self._starting_client_data: list[bytes] = []
        self._client_count_sequence = 0
        self._published_client_count_sequence = 0
        self._starting_client_count: tuple[int, int] | None = None
        self._runtime_error_signal.connect(
            self._handle_runtime_error,
            Qt.ConnectionType.QueuedConnection,
        )
        self._cleanup_finished_signal.connect(
            self._finish_stop,
            Qt.ConnectionType.QueuedConnection,
        )
        self._counters_refresh_signal.connect(self._refresh_counters)
        self._client_count_refresh_signal.connect(self._refresh_client_count)
        self._startup_drained_signal.connect(
            self._publish_started,
            Qt.ConnectionType.QueuedConnection,
        )

    @property
    def state(self) -> ServiceState:
        """Return the current lifecycle state."""
        with self._lock:
            return self._state

    @Slot(object)
    def start(self, config: BridgeConfig) -> None:
        """Synchronously open serial first, then start the Telnet listener."""
        with self._lock:
            if self._state not in (ServiceState.STOPPED, ServiceState.ERROR):
                current_state = self._state
            else:
                current_state = None
                self._generation += 1
                generation = self._generation
                self._state = ServiceState.STARTING
                self._rx_bytes = 0
                self._tx_bytes = 0
                self._published_rx_bytes = 0
                self._published_tx_bytes = 0
                self._starting_client_data.clear()
                self._client_count_sequence = 0
                self._published_client_count_sequence = 0
                self._starting_client_count = None

        if current_state is not None:
            if current_state is ServiceState.STOPPING:
                self.error_occurred.emit("服务正在停止，无法启动。")
            else:
                self.error_occurred.emit("服务正在运行，无法重复启动。")
            return

        self.state_changed.emit(ServiceState.STARTING, "正在启动")
        self.counters_changed.emit(0, 0)

        serial_worker: SerialWorker | None = None
        telnet_server: TelnetServer | None = None
        try:
            serial_worker = self._serial_worker_factory()
            telnet_server = self._telnet_server_factory()
            with self._lock:
                self._serial_worker = serial_worker
                self._telnet_server = telnet_server
                if self._session_hub is not None:
                    self._channel = self._session_hub.register(
                        config, lambda data: self.write_for_session(generation, data)
                    )

            serial_worker.open(
                config.serial,
                lambda data: self._handle_serial_data(generation, data),
                lambda message, error: self._queue_runtime_error(
                    generation, "serial", message, error
                ),
            )
        except Exception:
            LOGGER.exception("Failed to open serial port %s", config.serial.port)
            self._rollback_start(serial_worker, None)
            if self._finish_cancelled_start(generation):
                return
            self._finish_failed_start(generation, f"无法打开串口 {config.serial.port}。")
            return

        try:
            telnet_server.start(
                config.telnet,
                lambda data: self._handle_client_data(generation, data),
                lambda count: self._handle_client_count(generation, count),
                lambda message, error: self._queue_runtime_error(
                    generation, "telnet", message, error
                ),
            )
        except Exception as error:
            LOGGER.exception(
                "Failed to start Telnet listener on %s:%s",
                config.telnet.host,
                config.telnet.port,
            )
            self._rollback_start(serial_worker, telnet_server)
            if isinstance(error, OSError):
                user_message = (
                    f"无法监听 {config.telnet.host}:{config.telnet.port}，端口可能已被占用。"
                )
            else:
                user_message = "无法启动 Telnet 服务。"
            if self._finish_cancelled_start(generation):
                return
            self._finish_failed_start(generation, user_message)
            return

        serial_name, endpoint, command = self._runtime_values(config, telnet_server)
        with self._lock:
            start_aborted = (
                self._generation != generation or self._state is not ServiceState.STARTING
            )
            if start_aborted:
                start_cancelled = (
                    self._generation == generation and self._state is ServiceState.STOPPING
                )
            else:
                start_cancelled = False
                if self._starting_client_data:
                    startup_drain_thread = threading.Thread(
                        target=self._drain_starting_client_data,
                        args=(
                            generation,
                            serial_worker,
                            serial_name,
                            endpoint,
                            command,
                        ),
                        name="BridgeStartupDrain",
                        daemon=False,
                    )
                    self._startup_drain_thread = startup_drain_thread
                    starting_client_count = None
                else:
                    startup_drain_thread = None
                    self._state = ServiceState.RUNNING
                    starting_client_count = self._starting_client_count
                    self._starting_client_count = None

        if start_aborted:
            self._rollback_start(serial_worker, telnet_server)
            if start_cancelled:
                self._finish_stop(generation, "")
            return

        if startup_drain_thread is not None:
            startup_drain_thread.start()
            return

        if starting_client_count is not None:
            sequence, count = starting_client_count
            self._client_count_refresh_signal.emit(generation, sequence, count)
        self._publish_started(
            generation,
            serial_name,
            endpoint,
            command,
        )

    @Slot()
    def request_stop(self) -> None:
        """Start ordered cleanup on a background thread without blocking the GUI."""
        with self._lock:
            if self._state not in (ServiceState.STARTING, ServiceState.RUNNING):
                return
            generation = self._generation
            starting = self._state is ServiceState.STARTING
            self._state = ServiceState.STOPPING
            if self._channel is not None:
                self._channel.set_state("disconnected")
            if starting and self._startup_drain_thread is None:
                cleanup_thread = None
            else:
                cleanup_thread = threading.Thread(
                    target=self._cleanup_resources,
                    args=(generation, self._serial_worker, self._telnet_server),
                    name="BridgeStop",
                    daemon=False,
                )
                self._cleanup_thread = cleanup_thread

        self.state_changed.emit(ServiceState.STOPPING, "正在停止")
        if cleanup_thread is not None:
            cleanup_thread.start()

    def _rollback_start(
        self,
        serial_worker: SerialWorker | None,
        telnet_server: TelnetServer | None,
    ) -> None:
        if telnet_server is not None:
            try:
                telnet_server.stop()
            except Exception:
                LOGGER.exception("Failed to stop Telnet server during startup rollback")
        if serial_worker is not None:
            try:
                serial_worker.close()
            except Exception:
                LOGGER.exception("Failed to close serial worker during startup rollback")

    def _finish_failed_start(self, generation: int, user_message: str) -> None:
        with self._lock:
            if self._generation != generation:
                return
            self._serial_worker = None
            self._telnet_server = None
            self._startup_drain_thread = None
            self._starting_client_data.clear()
            self._starting_client_count = None
            self._state = ServiceState.ERROR
            if self._channel is not None:
                self._channel.set_state("disconnected")
        self.state_changed.emit(ServiceState.ERROR, "启动失败")
        self.error_occurred.emit(user_message)

    def _finish_cancelled_start(self, generation: int) -> bool:
        with self._lock:
            cancelled = self._generation == generation and self._state is ServiceState.STOPPING
        if cancelled:
            self._finish_stop(generation, "")
        return cancelled

    def _handle_serial_data(self, generation: int, data: bytes) -> None:
        immutable_data = bytes(data)
        with self._lock:
            if generation != self._generation or self._state not in (
                ServiceState.STARTING,
                ServiceState.RUNNING,
            ):
                return
            self._rx_bytes += len(immutable_data)
            counters = (self._rx_bytes, self._tx_bytes)
            telnet_server = self._telnet_server
            if self._channel is not None:
                self._channel.feed(immutable_data)

        self._counters_refresh_signal.emit(generation, *counters)
        self.serial_data.emit(immutable_data)
        if telnet_server is None:
            return
        try:
            telnet_server.broadcast(immutable_data)
        except Exception as error:
            self._queue_runtime_error(
                generation,
                "telnet",
                "Telnet broadcast failed",
                error,
            )

    def write_for_session(self, generation: int, data: bytes) -> int:
        """Write on the captured generation, returning actual TX bytes to MCP."""
        with self._lock:
            if generation != self._generation or self._state is not ServiceState.RUNNING:
                raise RuntimeError("Bridge disconnected; attach again after manual restart")
            worker = self._serial_worker
        if worker is None:
            raise RuntimeError("Serial port is not open")
        try:
            written = worker.write(data)
        except Exception as error:
            self._queue_runtime_error(generation, "serial", "Serial write failed", error)
            raise
        with self._lock:
            if generation == self._generation:
                self._tx_bytes += written
                self._counters_refresh_signal.emit(generation, self._rx_bytes, self._tx_bytes)
        return written

    def _handle_client_data(self, generation: int, data: bytes) -> None:
        immutable_data = bytes(data)
        with self._lock:
            if generation != self._generation:
                return
            if self._state is ServiceState.STARTING:
                self._starting_client_data.append(immutable_data)
                return
            if self._state is not ServiceState.RUNNING:
                return
            serial_worker = self._serial_worker
        if serial_worker is None:
            return

        try:
            written = serial_worker.write(immutable_data)
        except Exception as error:
            self._queue_runtime_error(
                generation,
                "serial",
                "Serial write failed",
                error,
            )
            return

        if written <= 0:
            return
        with self._lock:
            if generation != self._generation or self._state is not ServiceState.RUNNING:
                return
            self._tx_bytes += written
            counters = (self._rx_bytes, self._tx_bytes)
        self._counters_refresh_signal.emit(generation, *counters)

    def _drain_starting_client_data(
        self,
        generation: int,
        serial_worker: SerialWorker,
        serial_name: str,
        endpoint: str,
        command: str,
    ) -> None:
        while True:
            with self._lock:
                if generation != self._generation or self._state is not ServiceState.STARTING:
                    return
                if self._starting_client_data:
                    data = self._starting_client_data.pop(0)
                else:
                    self._state = ServiceState.RUNNING
                    starting_client_count = self._starting_client_count
                    self._starting_client_count = None
                    break

            try:
                written = serial_worker.write(data)
            except Exception as error:
                with self._lock:
                    if generation == self._generation and self._state is ServiceState.STARTING:
                        self._starting_client_data.clear()
                self._queue_runtime_error(
                    generation,
                    "serial",
                    "Serial write failed",
                    error,
                )
                return

            if written <= 0:
                continue
            with self._lock:
                if generation != self._generation or self._state is not ServiceState.STARTING:
                    return
                self._tx_bytes += written
                counters = (self._rx_bytes, self._tx_bytes)
            self._counters_refresh_signal.emit(generation, *counters)

        if starting_client_count is not None:
            sequence, count = starting_client_count
            self._client_count_refresh_signal.emit(generation, sequence, count)
        self._startup_drained_signal.emit(generation, serial_name, endpoint, command)

    @Slot(int, str, str, str)
    def _publish_started(
        self,
        generation: int,
        serial_name: str,
        endpoint: str,
        command: str,
    ) -> None:
        with self._lock:
            if generation != self._generation or self._state is not ServiceState.RUNNING:
                return
            if self._channel is not None:
                self._channel.set_state("running")
        self.runtime_changed.emit(serial_name, endpoint, command)
        self.state_changed.emit(ServiceState.RUNNING, "运行中")

    def _handle_client_count(self, generation: int, count: int) -> None:
        with self._lock:
            if generation != self._generation:
                return
            immutable_count = int(count)
            if self._state not in (ServiceState.STARTING, ServiceState.RUNNING):
                return
            self._client_count_sequence += 1
            update = (self._client_count_sequence, immutable_count)
            if self._state is ServiceState.STARTING:
                self._starting_client_count = update
                return
        self._client_count_refresh_signal.emit(generation, *update)

    @Slot(int, int, int)
    def _refresh_client_count(self, generation: int, sequence: int, count: int) -> None:
        with self._lock:
            if generation != self._generation or self._state not in (
                ServiceState.STARTING,
                ServiceState.RUNNING,
            ):
                return
            if sequence <= self._published_client_count_sequence:
                return
            self._published_client_count_sequence = sequence
        self.client_count_changed.emit(count)

    @Slot(int, int, int)
    def _refresh_counters(self, generation: int, rx_bytes: int, tx_bytes: int) -> None:
        with self._lock:
            if generation != self._generation or self._state not in (
                ServiceState.STARTING,
                ServiceState.RUNNING,
            ):
                return
            self._published_rx_bytes = max(self._published_rx_bytes, rx_bytes)
            self._published_tx_bytes = max(self._published_tx_bytes, tx_bytes)
            counters = (self._published_rx_bytes, self._published_tx_bytes)
        self.counters_changed.emit(*counters)

    def _queue_runtime_error(
        self,
        generation: int,
        source: str,
        message: str,
        error: BaseException,
    ) -> None:
        with self._lock:
            if generation == self._generation and self._channel is not None:
                self._channel.set_state("disconnected")
        LOGGER.error(
            "%s runtime error: %s",
            source,
            message,
            exc_info=(type(error), error, error.__traceback__),
        )
        self._runtime_error_signal.emit(generation, source)

    @Slot(int, str)
    def _handle_runtime_error(
        self,
        generation: int,
        source: str,
    ) -> None:
        with self._lock:
            if generation != self._generation or self._state not in (
                ServiceState.STARTING,
                ServiceState.RUNNING,
            ):
                return
        if source == "serial":
            self.error_occurred.emit("串口通信发生错误，服务已停止。")
        else:
            self.error_occurred.emit("Telnet 服务发生错误，服务已停止。")
        self.request_stop()

    def _cleanup_resources(
        self,
        generation: int,
        serial_worker: SerialWorker | None,
        telnet_server: TelnetServer | None,
    ) -> None:
        cleanup_error = False
        with self._lock:
            startup_drain_thread = self._startup_drain_thread
        if telnet_server is not None:
            try:
                telnet_server.stop()
            except Exception:
                cleanup_error = True
                LOGGER.exception("Failed to stop Telnet server")
        if serial_worker is not None:
            try:
                serial_worker.close()
            except Exception:
                cleanup_error = True
                LOGGER.exception("Failed to close serial worker")
        if (
            startup_drain_thread is not None
            and startup_drain_thread is not threading.current_thread()
        ):
            startup_drain_thread.join(timeout=STARTUP_DRAIN_JOIN_TIMEOUT)
            if startup_drain_thread.is_alive():
                cleanup_error = True
                LOGGER.error(
                    "Startup drain did not stop within %.1f seconds; continuing to wait",
                    STARTUP_DRAIN_JOIN_TIMEOUT,
                )
                while startup_drain_thread.is_alive():
                    startup_drain_thread.join(timeout=STARTUP_DRAIN_JOIN_TIMEOUT)
        message = "停止服务时发生错误，资源可能未完全释放。" if cleanup_error else ""
        self._cleanup_finished_signal.emit(generation, message)

    @Slot(int, str)
    def _finish_stop(self, generation: int, cleanup_error: str) -> None:
        with self._lock:
            if generation != self._generation or self._state is not ServiceState.STOPPING:
                return
            self._serial_worker = None
            self._telnet_server = None
            self._cleanup_thread = None
            self._startup_drain_thread = None
            self._starting_client_data.clear()
            self._starting_client_count = None
            self._state = ServiceState.STOPPED

        self.client_count_changed.emit(0)
        self.runtime_changed.emit("", "", "")
        self.state_changed.emit(ServiceState.STOPPED, "已停止")
        if cleanup_error:
            self.error_occurred.emit(cleanup_error)
        self.stop_finished.emit()

    @staticmethod
    def _runtime_values(
        config: BridgeConfig,
        telnet_server: TelnetServer,
    ) -> tuple[str, str, str]:
        bound_address = telnet_server.bound_address
        if bound_address is None:
            host, port = config.telnet.host, config.telnet.port
        else:
            host, port = bound_address
        endpoint = f"{host}:{port}"
        command = TelnetConfig(config.telnet.host, port).connection_command
        return config.serial.port, endpoint, command
