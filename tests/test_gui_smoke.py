"""Offscreen smoke tests for the Qt main window."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QFileDialog

from serial_telnet_bridge.bridge_page import BridgePage
from serial_telnet_bridge.main_window import MainWindow
from serial_telnet_bridge.models import ServiceState
from serial_telnet_bridge.save_dialog import TerminalSaveDialog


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
        self.saved_profiles: list[dict[str, object]] = []
        self.saved_geometry = b""

    def load_profiles(self) -> list[dict[str, object]]:
        return self.saved_profiles or [{**self.bridge, "auto_scroll": self.ui["auto_scroll"]}]

    def save_profiles(self, values: list[dict[str, object]]) -> None:
        self.saved_profiles = values

    def load_geometry(self) -> bytes:
        return self.saved_geometry

    def save_geometry(self, geometry: bytes) -> None:
        self.saved_geometry = geometry


def make_window(
    qtbot,
    *,
    ports: list[object] | None = None,
    settings: FakeSettings | None = None,
) -> tuple[BridgePage, FakeController, FakeSettings]:
    settings_store = settings or FakeSettings()
    window = MainWindow(
        controller_factory=FakeController,
        settings_store=settings_store,
        list_ports=lambda: list(ports or []),
        log_directory=Path.cwd(),
    )
    qtbot.addWidget(window)
    page = window.tabs.currentWidget()
    return page, page.controller, settings_store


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
    assert window.window().minimumWidth() >= 900
    assert window.window().minimumHeight() >= 560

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


def test_save_button_writes_utf8_using_real_dialog(qtbot, tmp_path: Path) -> None:
    window, controller, _settings = make_window(qtbot)
    controller.serial_data.emit("串口输出".encode())
    destination = tmp_path / "串口输出.txt"

    def select_destination():
        dialog = QApplication.activeModalWidget()
        assert isinstance(dialog, QFileDialog)
        dialog.selectFile(str(destination.with_suffix("")))
        dialog.accept()

    QTimer.singleShot(0, select_destination)
    window.save_button.click()

    assert destination.read_text(encoding="utf-8") == "串口输出"


def test_paste_address_and_enter_navigates_without_saving(qtbot, tmp_path: Path) -> None:
    page, _, _ = make_window(qtbot)
    folder = tmp_path / "串口 日志"
    folder.mkdir()
    dialog = TerminalSaveDialog(page, str(tmp_path), "terminal.txt")
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    qtbot.keyClick(dialog, Qt.Key.Key_L, Qt.KeyboardModifier.ControlModifier)
    QApplication.clipboard().setText(f'"{folder}"')
    qtbot.keyClick(dialog.address, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
    qtbot.keyClick(dialog.address, Qt.Key.Key_Return)
    assert dialog.isVisible() and Path(dialog.directory().absolutePath()) == folder
    assert Path(dialog.selectedFiles()[0]) == folder / "terminal.txt"
    dialog.address.setText(str(folder / "不存在"))
    qtbot.keyClick(dialog.address, Qt.Key.Key_Return)
    assert dialog.feedback.isVisible() and Path(dialog.directory().absolutePath()) == folder
    dialog.address.setText(str(tmp_path / "输出.txt"))
    qtbot.keyClick(dialog.address, Qt.Key.Key_Return)
    assert dialog.isVisible() and Path(dialog.selectedFiles()[0]) == tmp_path / "输出.txt"


def test_close_requests_async_stop_and_closes_after_stop_finished(qtbot) -> None:
    page, controller, settings = make_window(qtbot)
    window = page.window()
    window.show()
    controller.set_state(ServiceState.RUNNING, "运行中")
    window.add_button.click()
    second = window.tabs.currentWidget().controller
    second.set_state(ServiceState.RUNNING, "运行中")

    window.close()

    assert window.isVisible()
    assert controller.stop_calls == 1
    assert second.stop_calls == 1
    assert len(settings.saved_profiles) == 2
    assert settings.saved_geometry

    controller.state = ServiceState.STOPPED
    controller.stop_finished.emit()
    QApplication.processEvents()
    assert window.isVisible()
    second.set_state(ServiceState.STOPPED)
    second.stop_finished.emit()
    qtbot.waitUntil(lambda: not window.isVisible())


def test_tabs_start_independently_and_close_only_after_releasing_resources(qtbot) -> None:
    first, a, settings = make_window(
        qtbot, ports=[SimpleNamespace(device=p) for p in ("COM3", "COM4")]
    )
    window = first.window()
    first.start_stop_button.click()
    a.set_state(ServiceState.RUNNING)
    window.add_button.click()
    second = window.tabs.currentWidget()
    b = second.controller
    assert second.port_combo.currentData() == "COM4"
    assert second.telnet_port_spin.value() == 7001

    second.port_combo.setCurrentIndex(0)
    second.start_stop_button.click()
    assert "COM3" in second.status_label.text() and not b.start_calls
    second.port_combo.setCurrentIndex(1)
    second.host_edit.setText("0.0.0.0")
    second.telnet_port_spin.setValue(7000)
    second.start_stop_button.click()
    assert "7000" in second.status_label.text() and not b.start_calls

    second.telnet_port_spin.setValue(7001)
    second.start_stop_button.click()
    assert a.start_calls[0].serial.port == "COM3" and b.start_calls[0].serial.port == "COM4"
    b.set_state(ServiceState.RUNNING)
    a.serial_data.emit(b"first")
    b.serial_data.emit(b"second")
    a.client_count_changed.emit(2)
    assert first.terminal.toPlainText() == "first" and second.terminal.toPlainText() == "second"
    assert first.clients_label.text().endswith("2") and second.clients_label.text().endswith("0")
    window.tabs.tabCloseRequested.emit(0)
    assert window.tabs.count() == 2 and a.stop_calls == 1 and b.stop_calls == 0
    a.set_state(ServiceState.STOPPED)
    a.stop_finished.emit()
    assert window.tabs.count() == 1 and window.tabs.currentWidget() is second
    assert [profile["serial_port"] for profile in settings.saved_profiles] == ["COM4"]
    b.serial_data.emit(b"!")
    assert second.terminal.toPlainText() == "second!"
    b.set_state(ServiceState.STOPPED)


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
