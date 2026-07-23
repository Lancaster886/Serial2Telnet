"""Chinese desktop interface for the serial-to-Telnet bridge."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QTimer, QUrl, Slot
from PySide6.QtGui import QCloseEvent, QDesktopServices, QFont, QFontDatabase, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .controller import BridgeController
from .formatters import TerminalDecoder, format_byte_count
from .models import (
    BridgeConfig,
    SerialConfig,
    ServiceState,
    TelnetConfig,
    validate_bridge_config,
)
from .settings import AppSettings

PortEnumerator = Callable[[], Iterable[Any]]


class MainWindow(QMainWindow):
    """Present bridge configuration and controller signals without doing I/O."""

    def __init__(
        self,
        controller: BridgeController,
        settings_store: AppSettings,
        list_ports: PortEnumerator,
        log_directory: Path | None = None,
    ) -> None:
        super().__init__()
        self.controller = controller
        self.settings_store = settings_store
        self._list_ports = list_ports
        self._log_directory = Path(log_directory or Path.cwd())
        self._available_ports: set[str] = set()
        self._decoder = TerminalDecoder()
        self._state = getattr(controller, "state", ServiceState.STOPPED)
        self._run_error_message: str | None = None
        self._action_pending = False
        self._close_pending = False
        self._allow_close = False

        self.setWindowTitle("串口 Telnet 桥接器")
        self.resize(1100, 700)
        self.setMinimumSize(900, 560)
        self._build_ui()
        self._connect_signals()
        self._restore_settings()
        self._apply_state(self._state, self._default_state_text(self._state))

    def _build_ui(self) -> None:
        central = QWidget(self)
        central.setObjectName("centralWidget")
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(16, 16, 16, 12)
        root_layout.setSpacing(12)

        content_layout = QHBoxLayout()
        content_layout.setSpacing(14)
        root_layout.addLayout(content_layout, 1)

        left_panel = QWidget()
        left_panel.setObjectName("leftPanel")
        left_panel.setMinimumWidth(310)
        left_panel.setMaximumWidth(390)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(12)

        self.configuration_panel = QWidget()
        config_layout = QVBoxLayout(self.configuration_panel)
        config_layout.setContentsMargins(0, 0, 0, 0)
        config_layout.setSpacing(12)
        config_layout.addWidget(self._build_serial_group())
        config_layout.addWidget(self._build_telnet_group())
        left_layout.addWidget(self.configuration_panel)
        left_layout.addStretch(1)

        self.start_stop_button = QPushButton("启动桥接")
        self.start_stop_button.setObjectName("primaryButton")
        self.start_stop_button.setMinimumHeight(44)
        left_layout.addWidget(self.start_stop_button)
        content_layout.addWidget(left_panel)

        separator = QFrame()
        separator.setFrameShape(QFrame.Shape.VLine)
        separator.setFrameShadow(QFrame.Shadow.Sunken)
        content_layout.addWidget(separator)
        content_layout.addWidget(self._build_terminal_panel(), 1)

        self.status_label = QLabel("已停止")
        self.status_label.setObjectName("statusLabel")
        self.status_label.setProperty("state", "stopped")
        self.status_label.setMinimumHeight(34)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        root_layout.addWidget(self.status_label)
        self.setCentralWidget(central)

    def _build_serial_group(self) -> QGroupBox:
        group = QGroupBox("串口设置")
        layout = QFormLayout(group)
        layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        layout.setVerticalSpacing(9)

        port_row = QWidget()
        port_layout = QHBoxLayout(port_row)
        port_layout.setContentsMargins(0, 0, 0, 0)
        port_layout.setSpacing(6)
        self.port_combo = QComboBox()
        self.port_combo.setObjectName("portCombo")
        self.port_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.refresh_button = QPushButton("刷新")
        self.refresh_button.setObjectName("refreshPortsButton")
        port_layout.addWidget(self.port_combo, 1)
        port_layout.addWidget(self.refresh_button)
        layout.addRow("串口", port_row)

        self.baud_combo = self._make_combo(
            (
                (str(value), value)
                for value in (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600)
            ),
            "baudCombo",
        )
        layout.addRow("波特率", self.baud_combo)

        self.data_bits_combo = self._make_combo(
            ((str(value), value) for value in (5, 6, 7, 8)),
            "dataBitsCombo",
        )
        layout.addRow("数据位", self.data_bits_combo)

        self.stop_bits_combo = self._make_combo(
            (("1", 1.0), ("1.5", 1.5), ("2", 2.0)),
            "stopBitsCombo",
        )
        layout.addRow("停止位", self.stop_bits_combo)

        self.parity_combo = self._make_combo(
            (("无", "N"), ("偶校验", "E"), ("奇校验", "O"), ("标记", "M"), ("空格", "S")),
            "parityCombo",
        )
        layout.addRow("校验位", self.parity_combo)

        self.flow_control_combo = self._make_combo(
            (
                ("无", "none"),
                ("RTS/CTS", "rtscts"),
                ("XON/XOFF", "xonxoff"),
                ("DSR/DTR", "dsrdtr"),
            ),
            "flowControlCombo",
        )
        layout.addRow("流控制", self.flow_control_combo)
        return group

    def _build_telnet_group(self) -> QGroupBox:
        group = QGroupBox("Telnet 设置")
        layout = QFormLayout(group)
        layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        layout.setVerticalSpacing(9)

        self.host_edit = QLineEdit()
        self.host_edit.setObjectName("hostEdit")
        layout.addRow("监听地址", self.host_edit)

        self.telnet_port_spin = QSpinBox()
        self.telnet_port_spin.setObjectName("telnetPortSpin")
        self.telnet_port_spin.setRange(1, 65535)
        layout.addRow("监听端口", self.telnet_port_spin)

        command_row = QWidget()
        command_layout = QHBoxLayout(command_row)
        command_layout.setContentsMargins(0, 0, 0, 0)
        command_layout.setSpacing(6)
        self.command_edit = QLineEdit()
        self.command_edit.setObjectName("commandEdit")
        self.command_edit.setReadOnly(True)
        self.copy_button = QPushButton("复制")
        self.copy_button.setObjectName("copyCommandButton")
        command_layout.addWidget(self.command_edit, 1)
        command_layout.addWidget(self.copy_button)
        layout.addRow("连接命令", command_row)
        return group

    def _build_terminal_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        toolbar = QHBoxLayout()
        self.clear_button = QPushButton("清空")
        self.auto_scroll_checkbox = QCheckBox("自动滚动")
        self.save_button = QPushButton("保存文本")
        self.open_log_button = QPushButton("打开日志目录")
        toolbar.addWidget(self.clear_button)
        toolbar.addWidget(self.auto_scroll_checkbox)
        toolbar.addStretch(1)
        toolbar.addWidget(self.save_button)
        toolbar.addWidget(self.open_log_button)
        layout.addLayout(toolbar)

        self.terminal = QPlainTextEdit()
        self.terminal.setObjectName("terminal")
        self.terminal.setReadOnly(True)
        self.terminal.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.terminal.document().setMaximumBlockCount(50_000)
        self.terminal.setFont(self._terminal_font())
        layout.addWidget(self.terminal, 1)

        counters = QHBoxLayout()
        self.rx_label = QLabel("接收：0 B")
        self.tx_label = QLabel("发送：0 B")
        self.clients_label = QLabel("客户端：0")
        counters.addWidget(self.rx_label)
        counters.addWidget(self.tx_label)
        counters.addWidget(self.clients_label)
        counters.addStretch(1)
        layout.addLayout(counters)
        return panel

    @staticmethod
    def _make_combo(items: Iterable[tuple[str, object]], object_name: str) -> QComboBox:
        combo = QComboBox()
        combo.setObjectName(object_name)
        for label, value in items:
            combo.addItem(label, value)
        return combo

    @staticmethod
    def _terminal_font() -> QFont:
        available = set(QFontDatabase.families())
        for family in ("Cascadia Mono", "Consolas"):
            if family in available:
                font = QFont(family)
                font.setPointSize(10)
                return font
        font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        font.setPointSize(10)
        return font

    def _connect_signals(self) -> None:
        self.refresh_button.clicked.connect(self.refresh_ports)
        self.host_edit.textChanged.connect(self._update_connection_command)
        self.telnet_port_spin.valueChanged.connect(self._update_connection_command)
        self.copy_button.clicked.connect(self.copy_connection_command)
        self.start_stop_button.clicked.connect(self._toggle_service)
        self.clear_button.clicked.connect(self.terminal.clear)
        self.auto_scroll_checkbox.toggled.connect(self._auto_scroll_toggled)
        self.save_button.clicked.connect(self.save_terminal)
        self.open_log_button.clicked.connect(self.open_log_directory)

        self.controller.state_changed.connect(self._apply_state)
        self.controller.serial_data.connect(self._append_serial_data)
        self.controller.counters_changed.connect(self._update_counters)
        self.controller.client_count_changed.connect(self._update_client_count)
        self.controller.runtime_changed.connect(self._update_runtime)
        self.controller.error_occurred.connect(self._show_error)
        self.controller.stop_finished.connect(self._stop_finished)

    def _restore_settings(self) -> None:
        bridge = self.settings_store.load_bridge_values()
        ui = self.settings_store.load_ui_values()

        self._select_combo_data(self.baud_combo, bridge.get("baudrate", 115200))
        self._select_combo_data(self.data_bits_combo, bridge.get("bytesize", 8))
        self._select_combo_data(self.stop_bits_combo, bridge.get("stopbits", 1.0))
        self._select_combo_data(self.parity_combo, bridge.get("parity", "N"))
        self._select_combo_data(
            self.flow_control_combo,
            bridge.get("flow_control", "none"),
        )
        self.host_edit.setText(str(bridge.get("telnet_host", "127.0.0.1")))
        self.telnet_port_spin.setValue(int(bridge.get("telnet_port", 7000)))
        self.auto_scroll_checkbox.setChecked(bool(ui.get("auto_scroll", True)))
        self.refresh_ports(str(bridge.get("serial_port", "")))

        geometry = ui.get("geometry", b"")
        if geometry:
            self.restoreGeometry(bytes(geometry))
        self._update_connection_command()

    @staticmethod
    def _select_combo_data(combo: QComboBox, value: object) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    @Slot()
    def refresh_ports(self, preferred_port: str | None = None) -> None:
        """Refresh serial choices while preserving a selected missing device."""
        current = (
            preferred_port
            if isinstance(preferred_port, str)
            else str(self.port_combo.currentData() or "")
        )
        try:
            ports = list(self._list_ports())
        except Exception:
            ports = []
            self._set_status("无法枚举串口，请稍后重试。", "error")

        entries: list[tuple[str, str]] = []
        seen: set[str] = set()
        for port in ports:
            device = str(getattr(port, "device", "") or "").strip()
            if not device or device in seen:
                continue
            seen.add(device)
            description = str(getattr(port, "description", "") or "").strip()
            label = (
                device if not description or description == "n/a" else f"{device} — {description}"
            )
            entries.append((device, label))
        self._available_ports = seen

        self.port_combo.blockSignals(True)
        self.port_combo.clear()
        if current and current not in seen:
            self.port_combo.addItem(f"{current}（不可用）", current)
            self.port_combo.setItemData(0, "此串口当前不可用", role=3)
        for device, label in entries:
            self.port_combo.addItem(label, device)
        if not current and not entries:
            self.port_combo.addItem("未检测到串口", "")
        selected_index = self.port_combo.findData(current)
        self.port_combo.setCurrentIndex(selected_index if selected_index >= 0 else 0)
        self.port_combo.blockSignals(False)

    @Slot()
    def _toggle_service(self) -> None:
        if self._action_pending:
            return
        if self._state is ServiceState.RUNNING:
            self._action_pending = True
            self.start_stop_button.setEnabled(False)
            self.controller.request_stop()
            return
        if self._state in (ServiceState.STARTING, ServiceState.STOPPING):
            return

        config = self._current_config()
        errors = validate_bridge_config(config, self._available_ports)
        if errors:
            self._set_status(" ".join(errors), "error")
            return
        self._action_pending = True
        self.configuration_panel.setEnabled(False)
        self.start_stop_button.setEnabled(False)
        self._save_bridge_settings()
        self.controller.start(config)

    def _current_config(self) -> BridgeConfig:
        return BridgeConfig(
            serial=SerialConfig(
                port=str(self.port_combo.currentData() or ""),
                baudrate=int(self.baud_combo.currentData()),
                bytesize=int(self.data_bits_combo.currentData()),
                stopbits=float(self.stop_bits_combo.currentData()),
                parity=str(self.parity_combo.currentData()),
                flow_control=str(self.flow_control_combo.currentData()),
            ),
            telnet=TelnetConfig(
                host=self.host_edit.text().strip(),
                port=self.telnet_port_spin.value(),
            ),
        )

    @Slot(object, str)
    def _apply_state(self, state: ServiceState, text: str) -> None:
        try:
            state = ServiceState(state)
        except (TypeError, ValueError):
            return
        if self._state in (
            ServiceState.STARTING,
            ServiceState.RUNNING,
            ServiceState.STOPPING,
        ) and state in (ServiceState.STOPPED, ServiceState.ERROR):
            self._finish_terminal_stream()
        self._state = state
        self._action_pending = state in (ServiceState.STARTING, ServiceState.STOPPING)

        is_configurable = state in (ServiceState.STOPPED, ServiceState.ERROR)
        self.configuration_panel.setEnabled(is_configurable)
        if state is ServiceState.STARTING:
            self._run_error_message = None
            button_text, button_enabled, status_state = "正在启动…", False, "starting"
        elif state is ServiceState.RUNNING:
            button_text, button_enabled, status_state = "停止桥接", True, "running"
        elif state is ServiceState.STOPPING:
            button_text, button_enabled, status_state = "正在停止…", False, "stopping"
        elif state is ServiceState.ERROR:
            button_text, button_enabled, status_state = "重新启动", True, "error"
        else:
            button_text, button_enabled, status_state = "启动桥接", True, "stopped"
        self.start_stop_button.setText(button_text)
        self.start_stop_button.setEnabled(button_enabled)
        if self._run_error_message is not None:
            self._set_status(self._run_error_message, "error")
        else:
            self._set_status(text or self._default_state_text(state), status_state)

    @staticmethod
    def _default_state_text(state: ServiceState) -> str:
        return {
            ServiceState.STOPPED: "已停止",
            ServiceState.STARTING: "正在启动",
            ServiceState.RUNNING: "运行中",
            ServiceState.STOPPING: "正在停止",
            ServiceState.ERROR: "发生错误",
        }.get(state, "")

    def _set_status(self, text: str, state: str) -> None:
        self.status_label.setText(text)
        self.status_label.setProperty("state", state)
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)

    @Slot(bytes)
    def _append_serial_data(self, data: bytes) -> None:
        self._append_terminal_text(self._decoder.feed(bytes(data)))

    def _finish_terminal_stream(self) -> None:
        text = self._decoder.flush()
        self._decoder = TerminalDecoder()
        self._append_terminal_text(text)

    def _append_terminal_text(self, text: str) -> None:
        if not text:
            return
        scrollbar = self.terminal.verticalScrollBar()
        old_position = scrollbar.value()
        cursor = self.terminal.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text)
        if self.auto_scroll_checkbox.isChecked():
            scrollbar.setValue(scrollbar.maximum())
        else:
            scrollbar.setValue(old_position)

    @Slot(bool)
    def _auto_scroll_toggled(self, enabled: bool) -> None:
        if enabled:
            scrollbar = self.terminal.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())

    @Slot(int, int)
    def _update_counters(self, rx_bytes: int, tx_bytes: int) -> None:
        self.rx_label.setText(f"接收：{format_byte_count(rx_bytes)}")
        self.tx_label.setText(f"发送：{format_byte_count(tx_bytes)}")

    @Slot(int)
    def _update_client_count(self, count: int) -> None:
        self.clients_label.setText(f"客户端：{count}")

    @Slot(str, str, str)
    def _update_runtime(self, _serial_name: str, _endpoint: str, command: str) -> None:
        if command:
            self.command_edit.setText(command)
        else:
            self._update_connection_command()

    @Slot()
    def _update_connection_command(self) -> None:
        host = self.host_edit.text().strip()
        command = TelnetConfig(
            host or "127.0.0.1",
            self.telnet_port_spin.value(),
        ).connection_command
        self.command_edit.setText(command)

    @Slot()
    def copy_connection_command(self) -> None:
        QApplication.clipboard().setText(self.command_edit.text())
        self._set_status("连接命令已复制。", "info")

    @staticmethod
    def clipboard():
        """Return the application clipboard for integrations and tests."""
        return QApplication.clipboard()

    @Slot()
    def save_terminal(self) -> None:
        filename, _selected_filter = QFileDialog.getSaveFileName(
            self,
            "保存终端文本",
            "terminal.txt",
            "文本文件 (*.txt);;所有文件 (*)",
        )
        if not filename:
            return
        try:
            Path(filename).write_text(self.terminal.toPlainText(), encoding="utf-8")
        except OSError:
            self._set_status("无法保存终端文本。", "error")
            return
        self._set_status("终端文本已保存。", "info")

    @Slot()
    def open_log_directory(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._log_directory.resolve())))

    @Slot(str)
    def _show_error(self, message: str) -> None:
        self._run_error_message = message
        self._set_status(message, "error")

    def _save_bridge_settings(self) -> None:
        config = self._current_config()
        self.settings_store.save_bridge_values(
            {
                "serial_port": config.serial.port,
                "baudrate": config.serial.baudrate,
                "bytesize": config.serial.bytesize,
                "stopbits": config.serial.stopbits,
                "parity": config.serial.parity,
                "flow_control": config.serial.flow_control,
                "telnet_host": config.telnet.host,
                "telnet_port": config.telnet.port,
            }
        )

    def _save_settings(self) -> None:
        self._save_bridge_settings()
        self.settings_store.save_ui_values(
            {
                "auto_scroll": self.auto_scroll_checkbox.isChecked(),
                "geometry": bytes(self.saveGeometry()),
            }
        )

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        """Stop bridge resources asynchronously before allowing the window to close."""
        self._save_settings()
        if self._allow_close or self._state in (ServiceState.STOPPED, ServiceState.ERROR):
            event.accept()
            return
        event.ignore()
        if not self._close_pending:
            self._close_pending = True
            self.controller.request_stop()

    @Slot()
    def _stop_finished(self) -> None:
        if self._state in (
            ServiceState.STARTING,
            ServiceState.RUNNING,
            ServiceState.STOPPING,
        ):
            self._finish_terminal_stream()
        self._state = ServiceState.STOPPED
        self._action_pending = False
        if self._close_pending:
            self._allow_close = True
            QTimer.singleShot(0, self.close)
