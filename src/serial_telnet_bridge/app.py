"""Qt application bootstrap for the serial-to-Telnet bridge."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import replace

from PySide6.QtCore import QCoreApplication, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication
from serial.tools import list_ports

from .controller import BridgeController
from .logging_config import configure_logging
from .main_window import MainWindow
from .mcp_ui import McpManager
from .resources import resource_path
from .sessions import SessionHub
from .settings import AppSettings

ORGANIZATION_NAME = "SerialTelnetBridge"
APPLICATION_NAME = "串口 Telnet 桥接器"


def create_application(argv: Sequence[str] | None = None) -> QApplication:
    """Create and style the QApplication using Qt 6 high-DPI defaults."""
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    QCoreApplication.setOrganizationName(ORGANIZATION_NAME)
    QCoreApplication.setApplicationName(APPLICATION_NAME)
    app = QApplication(list(argv) if argv is not None else sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(resource_path("styles.qss").read_text(encoding="utf-8"))
    return app


def main(argv: Sequence[str] | None = None) -> int:
    """Configure services, show the main window, and enter the Qt event loop."""
    arguments = list(argv) if argv is not None else sys.argv
    parser = argparse.ArgumentParser(description="串口 Telnet 桥接器 + MCP")
    parser.add_argument("--mcp-port", type=int, help="覆盖已保存的 MCP 端口（仅本次运行）")
    parser.add_argument("--no-mcp", action="store_true", help="不启动 MCP 服务")
    options, qt_arguments = parser.parse_known_args(arguments[1:])
    if options.mcp_port is not None and not 1 <= options.mcp_port <= 65535:
        parser.error("--mcp-port 必须在 1 到 65535 之间")
    app = create_application([arguments[0], *qt_arguments])
    log_directory = configure_logging()
    hub = SessionHub()
    settings = AppSettings()
    config = settings.load_mcp()
    if options.mcp_port is not None:
        config = replace(config, port=options.mcp_port)
    manager = McpManager(hub, settings, config)
    window = MainWindow(
        settings_store=settings,
        list_ports=list_ports.comports,
        log_directory=log_directory,
        controller_factory=lambda: BridgeController(session_hub=hub),
        mcp_manager=manager,
    )
    if config.auto_start and not options.no_mcp:
        QTimer.singleShot(0, manager.start)
    window.show()
    try:
        return app.exec()
    finally:
        hub.close()
