"""Transfer policy, byte integrity, cleanup and real-shell Base64 tests."""

import hashlib
import io
import re
import subprocess
import threading
from pathlib import Path

import httpx
import pytest
from PySide6.QtCore import QSettings

from serial_telnet_bridge.models import BridgeConfig, SerialConfig, TelnetConfig
from serial_telnet_bridge.sessions import SessionHub
from serial_telnet_bridge.transfer_config import DavEndpoint, load_endpoints, save_endpoints
from serial_telnet_bridge.transfers import Board, TransferError, TransferService
from serial_telnet_bridge.webdav import CleanupJournal, DavError, WebDav
from serial_telnet_bridge.xmodem_transfer import receive_file, send_file, trailer


def test_config_roundtrip_and_password_not_in_repr(tmp_path):
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    endpoints = [DavEndpoint("http://primary/dav", "user", "secret"),
                 DavEndpoint("https://backup/dav", "user", "other-secret")]
    save_endpoints(endpoints, settings)
    assert load_endpoints(settings) == endpoints
    assert "secret" not in repr(endpoints)


def test_webdav_stream_and_failed_delete_survives_restart(tmp_path):
    payload = bytes(range(256)) * 40
    objects = {}
    fail_delete = True

    def handler(request):
        nonlocal fail_delete
        assert request.headers["authorization"].startswith("Basic ")
        if request.method == "PUT":
            objects[request.url.path] = request.read()
            return httpx.Response(201)
        if request.method == "GET":
            return httpx.Response(200, content=objects[request.url.path])
        if request.method == "DELETE":
            if fail_delete:
                return httpx.Response(503)
            objects.pop(request.url.path, None)
            return httpx.Response(204)
        raise AssertionError(request.method)

    journal = CleanupJournal(tmp_path / "cleanup.sqlite3")
    endpoint = DavEndpoint("http://primary", "u", "p")
    def factory(**kw):
        return httpx.Client(transport=httpx.MockTransport(handler), **kw)
    dav = WebDav(endpoint, journal, factory)
    name = dav.reserve()
    dav.put(name, iter([payload]), len(payload))
    target = tmp_path / "target"
    assert dav.get(name, target, len(payload), threading.Event()) == len(payload)
    assert target.read_bytes() == payload
    assert journal.pending() == []  # Active transfers never swept.
    assert not dav.finish(name)["deleted"]
    restarted = CleanupJournal(journal.path)
    assert restarted.pending() == [(endpoint.url, name)]
    fail_delete = False
    assert WebDav(endpoint, restarted, factory).delete(name)["deleted"]
    assert restarted.pending() == []


@pytest.mark.parametrize("primary_up,backup_up,board_online,expected", [
    (True, True, True, "primary"), (False, True, True, "backup"),
    (False, False, True, "unavailable"), (True, True, False, "serial"),
])
def test_ordered_selection_and_cleanup(tmp_path, primary_up, backup_up, board_online, expected):
    calls, deleted = [], []

    class FakeDav:
        def __init__(self, endpoint, journal):
            self.endpoint = endpoint

        def reserve(self):
            return "stb-test"

        def put(self, name, data, size):
            calls.append(self.endpoint.url)
            self.token = data
            up = primary_up if self.endpoint.url.endswith("primary") else backup_up
            if not up:
                raise DavError("PUT HTTP 503")

        def finish(self, name):
            deleted.append(self.endpoint.url)
            return {"deleted": True}

    class FakeBoard:
        def download(self, dav, name, scratch):
            self.token = dav.token
            return board_online

        def run(self, command):
            return 0, self.token.decode()

    service = TransferService(None, [DavEndpoint("http://primary"), DavEndpoint("http://backup")],
                              tmp_path, FakeDav)
    if expected == "unavailable":
        with pytest.raises(TransferError, match="webdav_unavailable"):
            service.select(FakeBoard(), "/tmp/probe", [])
    else:
        dav, _ = service.select(FakeBoard(), "/tmp/probe", [])
        assert (dav.endpoint.url.split("//")[1] if dav else "serial") == expected
    assert calls == deleted
    assert calls[0] == "http://primary"
    if expected == "primary":
        assert len(calls) == 1


def test_real_shell_base64_roundtrip_and_transaction_lock(tmp_path):
    shell = Path("C:/Program Files/Git/bin/sh.exe")
    if not shell.exists():
        pytest.skip("Git POSIX shell unavailable")
    hub = SessionHub()
    channel = hub.register(BridgeConfig(SerialConfig("COM3"), TelnetConfig()), lambda b: len(b))
    channel.set_state("running")
    sid = hub.attach("COM3")["session_id"]

    def writer(data):
        command = data.decode().rstrip("\r\n")
        completed = subprocess.run([str(shell), "-c", command], capture_output=True, timeout=10)
        channel.feed(completed.stdout + completed.stderr)
        return len(data)

    channel.writer = writer
    board = Board(hub, sid, threading.Event())
    board.tools = {"base64", "dd", "wc", "md5sum"}
    payload = bytes(range(256)) * 5 + b"last\x00\xff"
    source, staging, target = (tmp_path / name for name in ("source", "staging", "target"))
    source.write_bytes(payload)
    service = TransferService(hub, [], tmp_path)
    with hub.transaction(sid):
        # Concurrent operations are rejected even though this thread can nest operations.
        failures = []

        def concurrent():
            try:
                hub.execute(sid, "echo conflict")
            except ValueError as error:
                failures.append(str(error))

        worker = threading.Thread(target=concurrent)
        worker.start()
        worker.join()
        assert failures
        service.serial(board, "to_board", source, target, "unused", staging.as_posix(),
                       len(payload), {})
        assert staging.read_bytes() == payload
        size, algorithm, checksum = board.metadata(staging.as_posix())
        assert (size, algorithm, checksum) == (
            len(payload), "md5", hashlib.md5(payload).hexdigest(),
        )
        service.serial(board, "from_board", source, target, staging.as_posix(), "unused",
                       len(payload), {})
        assert target.read_bytes() == payload
        long_value = "ab'cd" * 200
        from serial_telnet_bridge.transfers import q

        _, output = board.run("printf %s " + q(long_value))
        assert output == long_value
        assert board.script_paths == []


class MockWire:
    def __init__(self, incoming):
        self.incoming = io.BytesIO(incoming)
        self.sent = []

    def read(self, size):
        value = self.incoming.read(size)
        assert len(value) == size
        return value

    def send(self, data):
        self.sent.append(data)


def test_xmodem_crc_send_and_receive_with_duplicate():
    payload = bytes(range(200))
    sender = MockWire(b"C\x06\x06\x06")
    send_file(sender, io.BytesIO(payload))
    first, second, end = sender.sent
    assert end == b"\x04"
    assert first[-2:] == trailer(first[3:-2], True)
    receiver = MockWire(first + first + second + end)
    target = io.BytesIO()
    receive_file(receiver, target, len(payload))
    assert target.getvalue() == payload
    assert receiver.sent == [b"C", b"\x06", b"\x06", b"\x06", b"\x06"]


def test_cancelled_board_never_sends():
    cancel = threading.Event()
    cancel.set()
    board = Board(None, "unused", cancel)
    with pytest.raises(TransferError, match="cancelled"):
        board.run("false")


def test_timeout_does_not_retry_or_claim_safe_shell():
    class Hub:
        calls = 0

        def execute(self, *args, **kwargs):
            self.calls += 1
            return {"completion_reason": "timeout", "command_id": "pending"}

    hub = Hub()
    board = Board(hub, "sid", threading.Event())
    with pytest.raises(TransferError, match="device_command_uncertain"):
        board.run("sleep 30")
    assert hub.calls == 1 and not board.safe


def test_no_secret_literals_in_source():
    # Prevent accidental configuration seeding from shipping with the application.
    source = Path("src/serial_telnet_bridge/transfer_config.py").read_text(encoding="utf-8")
    assert not re.search(r"https?://dav\.", source)


def test_data_phase_fails_over_and_cleans_every_object(tmp_path):
    payload = b"verified data"
    endpoints = [DavEndpoint("http://primary"), DavEndpoint("http://backup")]
    deleted = []

    class FakeDav:
        def __init__(self, endpoint, journal):
            self.endpoint = endpoint

        def reserve(self):
            return "stb-data"

        def get(self, name, target, max_bytes, cancel):
            target.write_bytes(payload)

        def finish(self, name):
            deleted.append(self.endpoint.url)
            return {"deleted": True}

    class FakeBoard:
        safe = True

        def upload(self, dav, *args):
            return dav.endpoint.url == "http://backup"

    service = TransferService(None, endpoints, tmp_path, FakeDav)
    result = {"cleanup": [], "attempts": []}
    target = tmp_path / "download"
    service.network(FakeBoard(), service.servers()[0], "from_board", None, target,
                    "/tmp/source", "/tmp/staging", "/tmp/probe", len(payload), "md5",
                    hashlib.md5(payload).hexdigest(), 100, threading.Event(), result)
    assert result["endpoint"] == "http://backup"
    assert deleted == ["http://primary", "http://backup"]
    assert result["attempts"][0]["status"] == "transfer_failed"


def test_uncertain_upload_never_retries_or_deletes_active_writer(tmp_path):
    endpoints = [DavEndpoint("http://primary"), DavEndpoint("http://backup")]
    puts = []

    class FakeDav:
        def __init__(self, endpoint, journal):
            self.endpoint, self.journal = endpoint, journal

        def reserve(self):
            self.journal.add(self.endpoint.url, "stb-active")
            return "stb-active"

        def finish(self, name):
            pytest.fail("Uncertain writer must not race DELETE")

    class FakeBoard:
        safe = True

        def upload(self, dav, *args):
            puts.append(dav.endpoint.url)
            self.safe = False
            raise TransferError("device_command_uncertain")

    service = TransferService(None, endpoints, tmp_path, FakeDav)
    result = {"cleanup": [], "attempts": []}
    with pytest.raises(TransferError, match="device_command_uncertain"):
        service.network(FakeBoard(), service.servers()[0], "from_board", None, None,
                        "/tmp/source", "/tmp/staging", "/tmp/probe", 1, "md5", "unused",
                        100, threading.Event(), result)
    assert puts == ["http://primary"]
    assert not result["cleanup"][0]["deleted"]
    assert service.journal.pending() == [("http://primary", "stb-active")]
    assert service.journal.pending(include_deferred=False) == []


def test_wrong_checksum_does_not_verify(tmp_path):
    target = tmp_path / "incomplete"
    target.write_bytes(b"incorrect")
    with pytest.raises(TransferError, match="checksum_mismatch"):
        TransferService.verify(None, "from_board", None, target, 9, "md5", "0" * 32)
