"""Global MCP settings dialog and non-blocking service lifecycle."""

import logging
import secrets
import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from .mcp_config import McpConfig
from .mcp_server import McpService
from .sessions import SessionHub
from .settings import AppSettings

LOGGER = logging.getLogger(__name__)


class McpManager(QObject):
    changed = Signal()
    finished = Signal()
    _completed = Signal(object, object, str)

    def __init__(
        self, hub: SessionHub, settings: AppSettings, config=None, service_factory=McpService,
    ):
        super().__init__()
        self.hub = hub
        self.settings = settings
        self.config = config or settings.load_mcp()
        self.active_config: McpConfig | None = None
        self.service = None
        self.busy = False
        self.error = ""
        self._closing = False
        self._factory = service_factory
        self._thread = None
        self._completed.connect(self._finish, Qt.ConnectionType.QueuedConnection)
        hub.suspend()

    @property
    def running(self):
        return self.service is not None and self.active_config is not None

    @property
    def url(self):
        return self.service.url if self.running else ""

    @property
    def status(self):
        if self.busy:
            return "正在应用…"
        if self.error:
            return f"操作失败：{self.error}"
        return "运行中" if self.running else "已停止"

    def save(self, config):
        if self.busy or self._closing:
            return False
        try:
            config.validate()
            self.settings.save_mcp(config)
        except (ValueError, OSError) as error:
            self.error = str(error)
            self.changed.emit()
            return False
        self.config = config
        self.error = ""
        self.changed.emit()
        return True

    def start(self, config=None):
        if self.busy or self._closing:
            return
        config = config or self.config
        try:
            config.validate()
        except ValueError as error:
            self.error = str(error)
            self.changed.emit()
            return
        self._launch(config)

    def stop(self):
        if not self.busy:
            self._launch(None)

    def shutdown(self):
        self._closing = True
        if not self.busy:
            self.stop()

    def _launch(self, target):
        self.busy = True
        self.error = ""
        self.changed.emit()
        current = self.service
        active = self.active_config

        def work():
            service, applied, error = current, active, ""
            try:
                if service is not None:
                    service.stop()
                service, applied = None, None
                if target is not None:
                    service = self._factory(
                        self.hub, port=target.port, host=target.host,
                        token=target.token if target.auth_enabled else "",
                    )
                    service.start()
                    applied = target
            except Exception as exception:
                LOGGER.exception("MCP lifecycle operation failed")
                error = str(exception)
                # Failed starts still own a socket/thread and need cleanup.
                if service is not None and applied is None:
                    try:
                        service.stop()
                        service = None
                    except Exception:
                        LOGGER.exception("MCP cleanup failed")
            self._completed.emit(service, applied, error)

        self._thread = threading.Thread(target=work, name="MCP-lifecycle", daemon=False)
        self._thread.start()

    def _finish(self, service, applied, error):
        self.service, self.active_config, self.error = service, applied, error
        self.busy = False
        self.changed.emit()
        if self._closing and service is not None and not error:
            self.stop()
        elif self._closing and service is None:
            self.finished.emit()


class McpDialog(QDialog):
    def __init__(self, manager: McpManager, parent=None):
        super().__init__(parent)
        self.manager = manager
        self.setWindowTitle("MCP 服务")
        self.setMinimumWidth(620)
        layout = QVBoxLayout(self)
        layout.setSpacing(14)
        title = QLabel("MCP 服务设置")
        title.setStyleSheet("font-size: 20px; font-weight: 600;")
        layout.addWidget(title)
        layout.addWidget(QLabel("供 AI 加入已启动的串口桥接 · Streamable HTTP"))

        runtime = QGroupBox("服务状态")
        runtime_layout = QVBoxLayout(runtime)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setObjectName("statusLabel")
        runtime_layout.addWidget(self.status_label)
        address_row = QHBoxLayout()
        self.url_edit = QLineEdit()
        self.url_edit.setReadOnly(True)
        self.url_edit.setPlaceholderText("启动后显示连接地址")
        self.copy_url = QPushButton("复制地址")
        self.copy_url.clicked.connect(lambda: QApplication.clipboard().setText(manager.url))
        address_row.addWidget(self.url_edit, 1)
        address_row.addWidget(self.copy_url)
        runtime_layout.addLayout(address_row)
        self.address_hint = QLabel()
        self.address_hint.setWordWrap(True)
        runtime_layout.addWidget(self.address_hint)
        layout.addWidget(runtime)

        self.configuration = QGroupBox("监听与认证")
        form = QFormLayout(self.configuration)
        self.host = QComboBox()
        self.host.setEditable(True)
        self.host.addItems(["127.0.0.1", "0.0.0.0"])
        self.host.setCurrentText(manager.config.host)
        form.addRow("监听地址", self.host)
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(manager.config.port)
        form.addRow("监听端口", self.port)
        self.auth = QCheckBox("启用 Bearer Token 认证")
        self.auth.setChecked(manager.config.auth_enabled)
        form.addRow("认证", self.auth)
        token_row = QHBoxLayout()
        self.token = QLineEdit(manager.config.token)
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.token.setPlaceholderText("输入或生成 Token")
        self.show_token = QPushButton("显示")
        self.show_token.setCheckable(True)
        self.show_token.toggled.connect(self._toggle_token)
        self.generate = QPushButton("生成")
        self.generate.clicked.connect(lambda: self.token.setText(secrets.token_urlsafe(32)))
        self.copy_token = QPushButton("复制")
        self.copy_token.clicked.connect(lambda: QApplication.clipboard().setText(self.token.text()))
        for widget in (self.token, self.show_token, self.generate, self.copy_token):
            token_row.addWidget(widget)
        form.addRow("Token", token_row)
        auth_hint = QLabel(
            "客户端请求头：Authorization: Bearer <token>\n"
            "Token 随配置保存在当前用户的应用设置中。"
        )
        auth_hint.setWordWrap(True)
        form.addRow("", auth_hint)
        self.auto_start = QCheckBox("随主程序自动启动 MCP")
        self.auto_start.setChecked(manager.config.auto_start)
        form.addRow("启动", self.auto_start)
        layout.addWidget(self.configuration)
        self.note = QLabel("保存配置不会立即改变正在运行的服务；点击“保存并重启”应用。")
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        buttons = QHBoxLayout()
        self.toggle = QPushButton()
        self.toggle.clicked.connect(self._toggle_service)
        self.save_button = QPushButton("保存配置")
        self.save_button.clicked.connect(lambda: manager.save(self.values()))
        self.apply_button = QPushButton()
        self.apply_button.setObjectName("primaryButton")
        self.apply_button.clicked.connect(self._apply)
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        buttons.addWidget(self.toggle)
        buttons.addStretch()
        for widget in (self.save_button, self.apply_button, close):
            buttons.addWidget(widget)
        layout.addLayout(buttons)
        self.auth.toggled.connect(self._auth_changed)
        manager.changed.connect(self.refresh)
        self._auth_changed()
        self.refresh()

    def values(self):
        return McpConfig(
            self.host.currentText().strip(), self.port.value(), self.auth.isChecked(),
            self.token.text(), self.auto_start.isChecked(),
        )

    def _toggle_token(self, checked):
        mode = QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        self.token.setEchoMode(mode)
        self.show_token.setText("隐藏" if checked else "显示")

    def _auth_changed(self):
        for widget in (self.token, self.show_token, self.generate, self.copy_token):
            widget.setEnabled(self.auth.isChecked())

    def _apply(self):
        if self.manager.save(self.values()):
            self.manager.start()

    def _toggle_service(self):
        if self.manager.running:
            self.manager.stop()
        else:
            self._apply()

    def refresh(self):
        manager = self.manager
        self.status_label.setText(manager.status)
        self.url_edit.setText(manager.url)
        self.copy_url.setEnabled(manager.running)
        self.configuration.setEnabled(not manager.busy)
        for widget in (self.toggle, self.save_button, self.apply_button):
            widget.setEnabled(not manager.busy)
        self.toggle.setText("停止 MCP" if manager.running else "启动 MCP")
        self.apply_button.setText("保存并重启" if manager.running else "保存并启动")
        active = manager.active_config
        hint = ""
        if active:
            hint = f"当前监听：{active.host}:{active.port} · "
            hint += "Token 认证已启用" if active.auth_enabled else "未启用认证"
            if active.host == "0.0.0.0":
                hint += "\n上方为本机连接地址；其他电脑请将 127.0.0.1 替换为本机局域网 IP。"
            if active != manager.config:
                hint += "\n已保存的配置与当前运行配置不同，重启后应用。"
        self.address_hint.setText(hint)
