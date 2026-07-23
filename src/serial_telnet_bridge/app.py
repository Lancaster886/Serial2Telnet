"""Qt application bootstrap for the serial-to-Telnet bridge."""

from __future__ import annotations

import sys
from collections.abc import Sequence

from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication
from serial.tools import list_ports

from .controller import BridgeController
from .logging_config import configure_logging
from .main_window import MainWindow
from .resources import resource_path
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
    app = create_application(argv)
    log_directory = configure_logging()
    controller = BridgeController()
    window = MainWindow(
        controller=controller,
        settings_store=AppSettings(),
        list_ports=list_ports.comports,
        log_directory=log_directory,
    )
    window.show()
    return app.exec()
