"""GUI configuration persistence and background MCP lifecycle tests."""

import threading

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QLineEdit

from serial_telnet_bridge.main_window import MainWindow
from serial_telnet_bridge.mcp_config import McpConfig
from serial_telnet_bridge.mcp_ui import McpDialog, McpManager
from serial_telnet_bridge.models import BridgeConfig, SerialConfig, TelnetConfig
from serial_telnet_bridge.sessions import SessionHub
from serial_telnet_bridge.settings import AppSettings


class FakeService:
    instances = []

    def __init__(self, hub, port, host, token):
        self.hub, self.port, self.host, self.token = hub, port, host, token
        self.url = f"http://127.0.0.1:{port}/mcp"
        self.thread_ids = []
        self.instances.append(self)

    def start(self):
        self.thread_ids.append(threading.get_ident())
        self.hub.resume()
        return self.url

    def stop(self):
        self.thread_ids.append(threading.get_ident())
        self.hub.suspend()


def make_manager(tmp_path):
    settings = AppSettings(QSettings(str(tmp_path / "app.ini"), QSettings.Format.IniFormat))
    hub = SessionHub()
    return McpManager(hub, settings, service_factory=FakeService)


def test_configuration_roundtrip_masks_token_and_validates(tmp_path, qtbot):
    manager = make_manager(tmp_path)
    dialog = McpDialog(manager)
    qtbot.addWidget(dialog)
    assert dialog.token.echoMode() == QLineEdit.EchoMode.Password
    dialog.host.setCurrentText("0.0.0.0")
    dialog.port.setValue(9876)
    dialog.auth.setChecked(True)
    dialog.generate.click()
    token = dialog.token.text()
    assert len(token) >= 32
    dialog.show_token.click()
    assert dialog.token.echoMode() == QLineEdit.EchoMode.Normal
    dialog.copy_token.click()
    assert QApplication.clipboard().text() == token
    dialog.auto_start.setChecked(False)
    dialog.save_button.click()
    expected = McpConfig("0.0.0.0", 9876, True, token, False)
    assert manager.settings.load_mcp() == expected
    assert token not in repr(expected)
    assert not manager.running
    dialog.token.clear()
    dialog.save_button.click()
    assert "Token" in manager.error
    assert manager.settings.load_mcp() == expected
    dialog.host.setCurrentText("bad host")
    dialog.apply_button.click()
    assert "IPv4" in manager.error
    assert not manager.busy


def test_start_save_restart_stop_preserves_bridge_and_invalidates_sessions(tmp_path, qtbot):
    manager = make_manager(tmp_path)
    channel = manager.hub.register(
        BridgeConfig(SerialConfig("COM3"), TelnetConfig()), lambda data: len(data),
    )
    channel.set_state("running")
    dialog = McpDialog(manager)
    qtbot.addWidget(dialog)
    dialog.toggle.click()
    qtbot.waitUntil(lambda: not manager.busy)
    assert manager.running
    old = manager.hub.attach("COM3")["session_id"]
    dialog.port.setValue(9876)
    dialog.save_button.click()
    assert manager.service.port == 8765
    assert "重启后应用" in dialog.address_hint.text()
    dialog.apply_button.click()
    qtbot.waitUntil(lambda: not manager.busy)
    assert manager.service.port == 9876
    assert channel.state == "running"
    assert old not in manager.hub._sessions
    assert manager.service.thread_ids == [manager._thread.ident]
    assert manager._thread.ident != threading.get_ident()
    dialog.toggle.click()
    qtbot.waitUntil(lambda: not manager.busy)
    assert not manager.running
    channel.feed(b"log while MCP stopped")
    dialog.toggle.click()
    qtbot.waitUntil(lambda: not manager.busy)
    sid = manager.hub.attach("COM3")["session_id"]
    assert manager.hub.read(sid, tail_lines=1)["output"] == "log while MCP stopped"
    with qtbot.waitSignal(manager.finished):
        manager.shutdown()


def test_shutdown_during_start_waits_then_stops(tmp_path, qtbot):
    manager = make_manager(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    class SlowService(FakeService):
        def start(self):
            entered.set()
            assert release.wait(3)
            return super().start()

    manager._factory = SlowService
    manager.start()
    assert entered.wait(1)
    manager.shutdown()
    with qtbot.waitSignal(manager.finished, timeout=3000):
        release.set()
    assert not manager.running
    assert not manager.busy


def test_failed_start_retains_saved_config_and_can_retry(tmp_path, qtbot):
    manager = make_manager(tmp_path)

    class FailingService(FakeService):
        def start(self):
            raise OSError("address in use")

    manager._factory = FailingService
    manager.save(McpConfig(port=9988))
    manager.start()
    qtbot.waitUntil(lambda: not manager.busy)
    assert "address in use" in manager.error
    assert not manager.running
    assert manager.settings.load_mcp().port == 9988
    manager._factory = FakeService
    manager.start()
    qtbot.waitUntil(lambda: not manager.busy)
    assert manager.running
    with qtbot.waitSignal(manager.finished):
        manager.shutdown()


def test_global_dialog_entry_status_and_window_shutdown(tmp_path, qtbot):
    manager = make_manager(tmp_path)
    window = MainWindow(manager.settings, lambda: [], mcp_manager=manager)
    qtbot.addWidget(window)
    window.show()
    window.mcp_button.click()
    dialog = window._mcp_dialog
    assert dialog.isVisible()
    dialog.toggle.click()
    qtbot.waitUntil(lambda: not manager.busy)
    assert "运行中" in window.statusBar().currentMessage()
    assert manager.url in window.statusBar().currentMessage()
    dialog.close()
    window.mcp_button.click()
    assert window._mcp_dialog is dialog
    with qtbot.waitSignal(manager.finished):
        window.close()
    qtbot.waitUntil(lambda: not window.isVisible())
    assert not manager.running
