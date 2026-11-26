"""Behavioral tests for history, command boundaries and cancellation guarantees."""

import re
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from serial_telnet_bridge.models import BridgeConfig, SerialConfig, TelnetConfig
from serial_telnet_bridge.sessions import SessionHub


def setup_bridge(capacity=1024, writer=None):
    hub = SessionHub(capacity)
    writes = []

    def write(data):
        writes.append(data)
        return len(data)

    channel = hub.register(
        BridgeConfig(SerialConfig("COM3"), TelnetConfig()), writer or write
    )
    channel.set_state("running")
    session_id = hub.attach("com3")["session_id"]
    return hub, channel, session_id, writes


def test_independent_cursors_tail_and_exact_binary_history():
    hub, channel, first, _ = setup_bridge()
    second = hub.attach("COM3")["session_id"]
    channel.feed(b"boot\nready>\xff")
    assert hub.read(first, mode="hex")["output"] == b"boot\nready>\xff".hex(" ")
    assert hub.read(first)["output"] == ""
    assert hub.read(second, tail_lines=1)["output"] == "ready>\ufffd"
    assert hub.read(second)["output"] == "boot\nready>\ufffd"


def test_overflow_is_distinct_from_pagination():
    hub, channel, session, _ = setup_bridge(capacity=8)
    channel.feed(b"0123456789")
    result = hub.read(session, max_bytes=4)
    assert result["output"] == "2345"
    assert result["dropped_bytes"] == 2
    assert result["truncated"]
    result = hub.read(session)
    assert result["output"] == "6789"
    assert result["dropped_bytes"] == 0


def test_utf8_split_across_calls_and_output_limit():
    hub, channel, session, _ = setup_bridge()
    channel.feed(b"abc\xe4\xbd")
    result = hub.read(session, max_bytes=4)
    assert result["output"] == "abc"
    assert result["next_cursor"] == 3
    channel.feed(b"\xa0")
    assert hub.read(session)["output"] == "你"


def test_execute_ignores_old_prompt_but_captures_immediate_reply():
    hub, channel, session, _ = setup_bridge()
    channel.feed(b"old ready>")

    def reply(data):
        assert data == b"status\r"
        channel.feed(b"running\r\nready>")
        return len(data)

    channel.writer = reply
    result = hub.execute(session, "status", expect="ready>", timeout_ms=200)
    assert result["output"] == "running\r\nready>"
    assert result["completion_reason"] == "matched"
    assert result["exit_code"] is None
    result = hub.execute(session, "status", expect="never", timeout_ms=10)
    assert result["completion_reason"] == "timeout"
    assert result["output"] == "running\r\nready>"


def test_idle_is_not_command_success_and_requires_new_data():
    hub, channel, session, writes = setup_bridge()
    channel.feed(b"old log")
    result = hub.execute(session, "test", timeout_ms=20, idle_ms=1)
    assert result["completion_reason"] == "timeout"
    assert result["output"] == ""
    assert writes == [b"test\r"]

    def reply(data):
        channel.feed(b"working")
        return len(data)

    channel.writer = reply
    assert hub.execute(session, "test", timeout_ms=200, idle_ms=1)[
        "completion_reason"
    ] == "idle"


def test_match_spans_chunks_and_is_not_limited_by_return_size():
    hub, channel, session, _ = setup_bridge()

    def reply(data):
        channel.feed(b"0123456789 rea")
        channel.feed(b"dy>")
        return len(data)

    channel.writer = reply
    result = hub.execute(session, "status", expect="ready>", max_bytes=4)
    assert result["matched"] == "ready>"
    assert result["output"] == "0123"
    assert result["truncated"]
    assert hub.read(session)["output"] == "456789 ready>"


def test_detach_cancels_conditional_send_and_keeps_bridge_alive():
    hub, channel, session, writes = setup_bridge()
    entered = threading.Event()
    original = hub._collect

    def collect(*args, **kwargs):
        entered.set()
        return original(*args, **kwargs)

    hub._collect = collect
    with ThreadPoolExecutor() as pool:
        task = pool.submit(hub.send, session, " ", wait_for="autoboot")
        assert entered.wait(1)
        assert hub.detach(session)["detached"]
        channel.feed(b"autoboot")
        assert task.result(timeout=1)["completion_reason"] == "cancelled"
    assert writes == []
    assert channel.state == "running"
    assert hub.detach(session)["detached"]


def test_detach_waits_for_inflight_physical_write():
    entered = threading.Event()
    release = threading.Event()

    def write(data):
        entered.set()
        assert release.wait(2)
        return len(data)

    hub, _, session, _ = setup_bridge(writer=write)
    with ThreadPoolExecutor() as pool:
        sender = pool.submit(hub.send, session, "x")
        assert entered.wait(1)
        detacher = pool.submit(hub.detach, session)
        try:
            assert not detacher.done()
        finally:
            release.set()
        sender.result(timeout=1)
        assert detacher.result(timeout=1)["detached"]
    with pytest.raises(ValueError, match="detached"):
        hub.send(session, "x")


def test_disconnect_wakes_wait_and_restart_never_rebinds_old_session():
    hub, channel, session, writes = setup_bridge()
    channel.feed(b"partial")
    channel.set_state("disconnected")
    result = hub.read(session, wait_for="ready", timeout_ms=120000)
    assert result["completion_reason"] == "disconnected"
    assert result["output"] == "partial"
    replacement = hub.register(channel.config, channel.writer)
    replacement.set_state("running")
    assert hub.send(session, "x")["completion_reason"] == "disconnected"
    assert writes == []
    assert hub.attach("COM3")["state"] == "running"


def test_conditional_send_only_triggers_on_new_output():
    hub, channel, session, writes = setup_bridge()
    channel.feed(b"ready>")
    result = hub.send(session, " ", wait_for="ready>", timeout_ms=10)
    assert result["bytes_written"] == 0
    assert writes == []


def test_same_port_rejects_parallel_commands_without_waiting_or_writing():
    hub, channel, session, writes = setup_bridge()
    second = hub.attach("COM3")["session_id"]
    with channel.transaction, pytest.raises(ValueError, match="busy"):
        hub.send(second, "x")
    assert writes == []
    assert hub.send(session, "03", mode="hex")["bytes_written"] == 1
    assert writes == [b"\x03"]


def test_trigger_registers_before_immediate_boot_prompt_and_sends_reply():
    hub, channel, session, writes = setup_bridge()

    def reboot(data):
        writes.append(data)
        if data == b"reboot\r":
            channel.feed(b"Hit any key to stop autoboot")
        return len(data)

    channel.writer = reboot
    result = hub.send(
        session, " ", wait_for="stop autoboot", trigger_command="reboot", timeout_ms=100,
    )
    assert result["completion_reason"] == "sent"
    assert writes == [b"reboot\r", b" "]


def test_partial_write_and_exception_never_retry():
    hub, channel, session, _ = setup_bridge(writer=lambda data: 1)
    assert hub.execute(session, "test")["completion_reason"] == "partial_write"

    def failing(data):
        raise OSError("unplugged")

    channel.writer = failing
    result = hub.execute(session, "test")
    assert result["completion_reason"] == "write_error"
    assert result["bytes_written"] is None
    assert result["write_outcome_uncertain"]


def test_invalid_parameters_are_rejected_before_writing():
    hub, _, session, writes = setup_bridge()
    for kwargs in ({"expect": "["}, {"timeout_ms": -1}, {"newline": "invalid"}):
        with pytest.raises(ValueError):
            hub.execute(session, "test", **kwargs)
    assert writes == []


def test_close_detaches_sessions_and_disallows_new_attach():
    hub, channel, session, _ = setup_bridge()
    hub.close()
    assert channel.state == "running"
    with pytest.raises(ValueError):
        hub.send(session, "x")
    with pytest.raises(RuntimeError):
        hub.attach("COM3")


def shell_marker(payload):
    token = re.search(rb"'__MCP_' '([0-9a-f]{32})'", payload).group(1)
    return b"__MCP_" + token


@pytest.mark.parametrize("exit_code", [0, 1, 2, 127, 130])
def test_posix_exit_status_not_confused_by_echo_or_truncation(exit_code):
    hub, channel, session, _ = setup_bridge(capacity=4096)

    def reply(data):
        channel.feed(data + b"\n" + b"output\n" * 80)
        channel.feed(shell_marker(data) + f":{exit_code}\r\n".encode())
        return len(data)

    channel.writer = reply
    result = hub.execute(session, "false", execution_mode="posix", max_bytes=32)
    assert result["completion_reason"] == "shell_exit"
    assert result["exit_code"] == exit_code
    assert result["command_completed"]
    assert result["truncated"]
    assert not result["prompt_matched"]


def test_posix_timeout_resume_split_marker_and_prompt():
    hub, channel, session, writes = setup_bridge()

    def reply(data):
        writes.append(data)
        channel.feed(b"early prompt#\nworking\n" + shell_marker(data)[:15])
        return len(data)

    channel.writer = reply
    result = hub.execute(
        session, "sleep 2", execution_mode="posix", expect="prompt#", timeout_ms=1,
    )
    assert result["timed_out"]
    assert result["exit_code"] is None
    channel.feed(shell_marker(writes[0])[15:] + b":7\r\npro")
    resumed = hub.read(
        session, command_id=result["command_id"], wait_for="prompt#", timeout_ms=1,
    )
    assert resumed["exit_code"] == 7
    assert resumed["command_completed"]
    assert resumed["timed_out"]
    assert not resumed["prompt_matched"]
    channel.feed(b"mpt#")
    resumed = hub.read(
        session, command_id=result["command_id"], wait_for="prompt#", timeout_ms=10,
    )
    assert resumed["prompt_matched"]
    assert len(writes) == 1


def test_echo_alone_cannot_complete_posix_command():
    hub, channel, session, _ = setup_bridge()

    def echo(data):
        channel.feed(data + b"\nprompt#")
        return len(data)

    channel.writer = echo
    result = hub.execute(session, "true", execution_mode="posix", timeout_ms=1)
    assert result["exit_code"] is None
    assert result["timed_out"]


def test_clean_pages_preserve_raw_output_and_byte_cursors():
    hub, channel, session, _ = setup_bridge()
    raw = b"abc\r\r\n\x1b[32mhello\x1b[0m\r\n"
    channel.feed(raw)
    clean, original = "", ""
    while True:
        result = hub.read(session, max_bytes=4, clean=True)
        clean += result["clean_output"]
        original += result["output"]
        if not result["pending"]:
            break
    assert clean == "abc\nhello\n"
    assert original.encode() == raw
    assert result["next_cursor"] == len(raw)


def test_disconnected_pagination_does_not_split_utf8():
    hub, channel, session, _ = setup_bridge()
    channel.feed("abc你好".encode())
    channel.set_state("disconnected")
    first = hub.read(session, max_bytes=4)
    second = hub.read(session)
    assert first["output"] + second["output"] == "abc你好"


def test_posix_invalid_options_do_not_write():
    hub, _, session, writes = setup_bridge()
    for command, kwargs in [("a\nb", {}), ("true", {"newline": "none"})]:
        with pytest.raises(ValueError):
            hub.execute(session, command, execution_mode="posix", **kwargs)
    assert writes == []


@pytest.mark.parametrize("command,code", [
    ("true", 0), ("false", 1), ("exit 7", 7), ("exec false", 1),
    ("if", 2), ("printf '%s' \"a'b\"", 0),
])
def test_posix_wrapper_in_real_shell(command, code):
    executable = shutil.which("sh")
    if executable is None:
        git_shell = Path("C:/Program Files/Git/bin/sh.exe")
        if not git_shell.exists():
            pytest.skip("No local POSIX shell available")
        executable = str(git_shell)
    hub, channel, session, _ = setup_bridge(capacity=4096)

    def run(data):
        completed = subprocess.run(
            [executable, "-c", data.decode().rstrip("\r\n")],
            capture_output=True, timeout=5,
        )
        channel.feed(completed.stdout + completed.stderr)
        return len(data)

    channel.writer = run
    result = hub.execute(session, command, execution_mode="posix", timeout_ms=500)
    assert result["exit_code"] == code
    assert result["command_completed"]
