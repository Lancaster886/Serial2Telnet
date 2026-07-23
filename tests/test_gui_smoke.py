"""Offscreen smoke tests for the Qt main window."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QFileDialog

from serial_telnet_bridge.main_window import MainWindow
from serial_telnet_bridge.models import ServiceState


class FakeController(QObject):
    state_changed = Signal(object, str)
    serial_data = Signal(bytes)
    counters_changed = Signal(int, int)
    client_count_changed = Signal(int)
    runtime_changed = Signal(str, str, str)
    error_occurred = Signal(str)
    stop_finished = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.state = ServiceState.STOPPED
        self.start_calls: list[object] = []
        self.stop_calls = 0

    def start(self, config: object) -> None:
        self.start_calls.append(config)

    def request_stop(self) -> None:
        self.stop_calls += 1

    def set_state(self, state: ServiceState, text: str = "") -> None:
        self.state = state
        self.state_changed.emit(state, text)


class FakeSettings:
    def __init__(
        self,
        bridge: dict[str, object] | None = None,
        ui: dict[str, object] | None = None,
    ) -> None:
        self.bridge = {
            "serial_port": "",
            "baudrate": 115200,
            "bytesize": 8,
            "stopbits": 1.0,
            "parity": "N",
            "flow_control": "none",
            "telnet_host": "127.0.0.1",
            "telnet_port": 7000,
        }
        if bridge:
            self.bridge.update(bridge)
        self.ui = {"auto_scroll": True, "geometry": b""}
        if ui:
            self.ui.update(ui)
        self.saved_bridge: dict[str, object] | None = None
        self.saved_ui: dict[str, object] | None = None

    def load_bridge_values(self) -> dict[str, object]:
        return dict(self.bridge)

    def save_bridge_values(self, values: dict[str, object]) -> None:
        self.saved_bridge = dict(values)

    def load_ui_values(self) -> dict[str, object]:
        return dict(self.ui)

    def save_ui_values(self, values: dict[str, object]) -> None:
        self.saved_ui = dict(values)


def make_window(
    qtbot,
    *,
    ports: list[object] | None = None,
    settings: FakeSettings | None = None,
) -> tuple[MainWindow, FakeController, FakeSettings]:
    controller = FakeController()
    settings_store = settings or FakeSettings()
    window = MainWindow(
        controller=controller,
        settings_store=settings_store,
        list_ports=lambda: list(ports or []),
        log_directory=Path.cwd(),
    )
    qtbot.addWidget(window)
    return window, controller, settings_store


def test_no_serial_ports_is_safe_and_defaults_are_restored(qtbot) -> None:
    window, controller, _settings = make_window(qtbot)

    assert window.port_combo.count() == 1
    assert window.port_combo.currentData() == ""
    assert "未检测到串口" in window.port_combo.currentText()
    assert window.baud_combo.currentData() == 115200
    assert window.data_bits_combo.currentData() == 8
    assert window.stop_bits_combo.currentData() == 1.0
    assert window.parity_combo.currentData() == "N"
    assert window.flow_control_combo.currentData() == "none"
    assert window.host_edit.text() == "127.0.0.1"
    assert window.telnet_port_spin.value() == 7000
    assert window.terminal.document().maximumBlockCount() == 50_000
    assert window.minimumWidth() >= 900
    assert window.minimumHeight() >= 560

    window.start_stop_button.click()
    assert controller.start_calls == []
    assert "请选择串口" in window.status_label.text()


def test_refresh_preserves_a_saved_missing_port_and_marks_it_unavailable(qtbot) -> None:
    settings = FakeSettings({"serial_port": "COM9"})
    ports = [SimpleNamespace(device="COM3", description="USB Serial")]
    window, _controller, _settings = make_window(qtbot, ports=ports, settings=settings)

    assert window.port_combo.currentData() == "COM9"
    assert "不可用" in window.port_combo.currentText()

    window.refresh_ports()

    assert window.port_combo.currentData() == "COM9"
    assert "不可用" in window.port_combo.currentText()
    assert "COM3" in [window.port_combo.itemData(i) for i in range(window.port_combo.count())]


def test_running_state_disables_configuration_and_stop_restores_it(qtbot) -> None:
    ports = [SimpleNamespace(device="COM3", description="USB Serial")]
    window, controller, _settings = make_window(qtbot, ports=ports)

    controller.set_state(ServiceState.RUNNING, "运行中")

    assert not window.configuration_panel.isEnabled()
    assert window.start_stop_button.isEnabled()
    assert "停止" in window.start_stop_button.text()
    assert window.status_label.property("state") == "running"

    window.start_stop_button.click()
    window.start_stop_button.click()
    assert controller.stop_calls == 1

    controller.set_state(ServiceState.STOPPED, "已停止")
    assert window.configuration_panel.isEnabled()
    assert window.start_stop_button.isEnabled()
    assert "启动" in window.start_stop_button.text()


def test_terminal_incremental_decode_auto_scroll_and_clear_preserves_counters(qtbot) -> None:
    window, controller, _settings = make_window(qtbot)
    scrollbar = window.terminal.verticalScrollBar()

    controller.serial_data.emit(b"\xe4\xbd")
    assert window.terminal.toPlainText() == ""
    controller.serial_data.emit(b"\xa0")
    assert window.terminal.toPlainText() == "你"

    for line in range(100):
        controller.serial_data.emit(f"\nline-{line}".encode())
    assert scrollbar.value() == scrollbar.maximum()

    window.auto_scroll_checkbox.setChecked(False)
    scrollbar.setValue(0)
    controller.serial_data.emit(b"\nlast")
    assert scrollbar.value() == 0

    controller.counters_changed.emit(2048, 1024)
    controller.client_count_changed.emit(3)
    before = (window.rx_label.text(), window.tx_label.text(), window.clients_label.text())
    window.clear_button.click()
    assert window.terminal.toPlainText() == ""
    assert (window.rx_label.text(), window.tx_label.text(), window.clients_label.text()) == before


def test_terminal_decoder_flushes_and_resets_between_service_runs(qtbot) -> None:
    window, controller, _settings = make_window(qtbot)
    controller.set_state(ServiceState.RUNNING, "运行中")

    controller.serial_data.emit(b"\xe4\xbd")
    controller.set_state(ServiceState.STOPPED, "已停止")

    assert window.terminal.toPlainText() == "\ufffd"

    controller.set_state(ServiceState.RUNNING, "运行中")
    controller.serial_data.emit(b"\xa0")

    assert window.terminal.toPlainText() == "\ufffd\ufffd"
    assert "你" not in window.terminal.toPlainText()


def test_enabling_auto_scroll_moves_terminal_to_bottom(qtbot) -> None:
    window, controller, _settings = make_window(qtbot)
    window.auto_scroll_checkbox.setChecked(False)
    for line in range(100):
        controller.serial_data.emit(f"line-{line}\n".encode())
    scrollbar = window.terminal.verticalScrollBar()
    scrollbar.setValue(0)

    window.auto_scroll_checkbox.setChecked(True)

    assert scrollbar.value() == scrollbar.maximum()


def test_wildcard_host_command_is_read_only_and_copies_to_clipboard(qtbot) -> None:
    window, _controller, _settings = make_window(qtbot)
    window.host_edit.setText("0.0.0.0")
    window.telnet_port_spin.setValue(7001)

    assert window.command_edit.isReadOnly()
    assert window.command_edit.text() == "telnet <本机IP> 7001"

    window.copy_button.click()
    assert window.clipboard().text() == "telnet <本机IP> 7001"


def test_save_terminal_uses_utf8_and_file_dialog(qtbot, monkeypatch, tmp_path: Path) -> None:
    window, controller, _settings = make_window(qtbot)
    controller.serial_data.emit("串口输出".encode())
    destination = tmp_path / "terminal.txt"
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *_args, **_kwargs: (str(destination), "Text files (*.txt)"),
    )

    window.save_terminal()

    assert destination.read_text(encoding="utf-8") == "串口输出"


def test_close_requests_async_stop_and_closes_after_stop_finished(qtbot) -> None:
    window, controller, settings = make_window(qtbot)
    window.show()
    controller.set_state(ServiceState.RUNNING, "运行中")

    window.close()

    assert window.isVisible()
    assert controller.stop_calls == 1
    assert settings.saved_bridge is not None
    assert settings.saved_ui is not None

    controller.state = ServiceState.STOPPED
    controller.stop_finished.emit()
    qtbot.waitUntil(lambda: not window.isVisible())


def test_status_and_runtime_controls_follow_controller_signals(qtbot) -> None:
    window, controller, _settings = make_window(qtbot)

    controller.runtime_changed.emit("COM3", "127.0.0.1:7000", "telnet 127.0.0.1 7000")
    controller.counters_changed.emit(1536, 512)
    controller.client_count_changed.emit(2)
    controller.error_occurred.emit("测试错误")

    assert window.command_edit.text() == "telnet 127.0.0.1 7000"
    assert window.rx_label.text().endswith("1.5 KB")
    assert window.tx_label.text().endswith("512 B")
    assert window.clients_label.text().endswith("2")
    assert window.status_label.text() == "测试错误"
    assert window.status_label.property("state") == "error"


def test_runtime_error_survives_automatic_stop_until_next_start(qtbot) -> None:
    window, controller, _settings = make_window(qtbot)
    controller.set_state(ServiceState.RUNNING, "运行中")

    controller.error_occurred.emit("RUNTIME-ERROR")
    controller.set_state(ServiceState.STOPPING, "正在停止")
    controller.set_state(ServiceState.STOPPED, "已停止")

    assert window.status_label.text() == "RUNTIME-ERROR"
    assert window.status_label.property("state") == "error"

    controller.set_state(ServiceState.STARTING, "正在启动")

    assert window.status_label.text() == "正在启动"
    assert window.status_label.property("state") == "starting"
