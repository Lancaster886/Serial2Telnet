"""Tabbed workspace for independent serial bridges."""

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QTimer, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QHBoxLayout, QMainWindow, QPushButton, QTabWidget, QWidget

from .bridge_page import BridgePage, PortEnumerator
from .controller import BridgeController
from .mcp_ui import McpDialog, McpManager
from .models import BridgeConfig, ServiceState
from .settings import AppSettings
from .transfer_ui import TransferDialog

IDLE = (ServiceState.STOPPED, ServiceState.ERROR)


class MainWindow(QMainWindow):
    def __init__(
        self,
        settings_store: AppSettings,
        list_ports: PortEnumerator,
        log_directory: Path | None = None,
        controller_factory: Callable[[], BridgeController] = BridgeController,
        mcp_manager: McpManager | None = None,
    ) -> None:
        super().__init__()
        self.settings_store = settings_store
        self._list_ports = list_ports
        self._log_directory = log_directory
        self._controller_factory = controller_factory
        self._closing = False
        self.mcp_manager = mcp_manager
        self._mcp_dialog = None
        self._transfer_dialog = None
        self._mcp_stopped = mcp_manager is None
        self._pending: set[BridgePage] = set()
        self.setWindowTitle("串口 Telnet 桥接器")
        self.resize(1100, 740)
        self.setMinimumSize(900, 560)
        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        self.add_button = QPushButton("＋ 新建桥接")
        self.add_button.clicked.connect(self.add_bridge)
        corner = QWidget()
        corner_layout = QHBoxLayout(corner)
        corner_layout.setContentsMargins(0, 0, 0, 0)
        self.mcp_button = QPushButton("MCP 服务")
        self.mcp_button.setEnabled(mcp_manager is not None)
        self.mcp_button.clicked.connect(self._show_mcp)
        corner_layout.addWidget(self.mcp_button)
        self.transfer_button = QPushButton("文件传输")
        self.transfer_button.clicked.connect(self._show_transfer)
        corner_layout.addWidget(self.transfer_button)
        corner_layout.addWidget(self.add_button)
        self.tabs.setCornerWidget(corner)
        if mcp_manager is not None:
            mcp_manager.changed.connect(self._mcp_status)
            mcp_manager.finished.connect(self._mcp_finished)
            self._mcp_status()
        self.setCentralWidget(self.tabs)
        for profile in settings_store.load_profiles():
            self._add_page(profile)
        geometry = settings_store.load_geometry()
        if geometry:
            self.restoreGeometry(geometry)

    def _pages(self) -> list[BridgePage]:
        return [self.tabs.widget(i) for i in range(self.tabs.count())]

    def _show_mcp(self):
        if self._mcp_dialog is None:
            self._mcp_dialog = McpDialog(self.mcp_manager, self)
        self._mcp_dialog.show()
        self._mcp_dialog.raise_()
        self._mcp_dialog.activateWindow()

    def _show_transfer(self):
        if self._transfer_dialog is None:
            self._transfer_dialog = TransferDialog(self)
        self._transfer_dialog.show()
        self._transfer_dialog.raise_()
        self._transfer_dialog.activateWindow()

    def _mcp_status(self):
        manager = self.mcp_manager
        self.statusBar().showMessage(f"MCP：{manager.status}  {manager.url}")

    def _mcp_finished(self):
        self._mcp_stopped = True
        if self._closing:
            QTimer.singleShot(0, self.close)

    def _add_page(self, profile: dict[str, object]) -> BridgePage:
        page = BridgePage(
            self._controller_factory(), profile, self._list_ports, self._log_directory
        )
        page.controller.setParent(page)
        self.tabs.addTab(page, page.caption)
        page.caption_changed.connect(
            lambda: self.tabs.setTabText(self.tabs.indexOf(page), page.caption)
        )
        page.start_requested.connect(lambda config: self._start(page, config))
        page.controller.stop_finished.connect(lambda: self._stop_finished(page))
        return page

    @Slot()
    def add_bridge(self) -> None:
        pages = self._pages()
        ports = {page.telnet_port_spin.value() for page in pages}
        port = next((p for p in range(7000, 65536) if p not in ports), 7000)
        page = self._add_page({"telnet_port": port})
        used = {other.port_combo.currentData() for other in pages}
        for i in range(page.port_combo.count()):
            if page.port_combo.itemData(i) not in used:
                page.port_combo.setCurrentIndex(i)
                break
        self.tabs.setCurrentWidget(page)

    def _start(self, page: BridgePage, config: BridgeConfig) -> None:
        for other in self._pages():
            if other is page or other.controller.state in IDLE:
                continue
            active = other.current_config()
            if active.serial.port.casefold() == config.serial.port.casefold():
                page.show_conflict(f"串口 {config.serial.port} 已被其他桥接使用。")
                return
            hosts = {active.telnet.host.lower(), config.telnet.host.lower()}
            if active.telnet.port == config.telnet.port and (len(hosts) == 1 or "0.0.0.0" in hosts):
                page.show_conflict(f"监听端口 {config.telnet.port} 已被其他桥接使用。")
                return
        self._save_profiles()
        page.start(config)

    def _save_profiles(self) -> None:
        self.settings_store.save_profiles([page.profile() for page in self._pages()])

    def _close_tab(self, index: int) -> None:
        page = self.tabs.widget(index)
        if page.controller.state in IDLE:
            self._remove_page(page)
        else:
            self._stop_for_close(page)

    def _stop_for_close(self, page: BridgePage) -> None:
        if page in self._pending:
            return
        self._pending.add(page)
        page.setEnabled(False)
        if page.controller.state is not ServiceState.STOPPING:
            page.controller.request_stop()

    def _stop_finished(self, page: BridgePage) -> None:
        if page not in self._pending:
            return
        self._pending.remove(page)
        if not self._closing:
            self._remove_page(page)
        elif not self._pending:
            QTimer.singleShot(0, self.close)

    def _remove_page(self, page: BridgePage) -> None:
        self.tabs.removeTab(self.tabs.indexOf(page))
        page.deleteLater()
        if not self.tabs.count():
            self.add_bridge()
        self._save_profiles()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if not self._closing:
            self._closing = True
            self.tabs.setEnabled(False)
            if self._mcp_dialog is not None:
                self._mcp_dialog.close()
            if self.mcp_manager is not None:
                self.mcp_manager.shutdown()
            self._save_profiles()
            self.settings_store.save_geometry(bytes(self.saveGeometry()))
            for page in self._pages():
                if page.controller.state not in IDLE:
                    self._stop_for_close(page)
        if self._pending or not self._mcp_stopped:
            event.ignore()
        else:
            event.accept()
