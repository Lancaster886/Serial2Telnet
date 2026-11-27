"""GUI-independent shared RX history and cancellable AI serial sessions."""

from __future__ import annotations

import codecs
import os
import shlex
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field

import regex

from .models import BridgeConfig
from .terminal_text import readable_page

NEWLINES = {"none": b"", "cr": b"\r", "lf": b"\n", "crlf": b"\r\n"}
ENCODINGS = {"utf-8", "ascii", "latin-1", "gbk", "gb18030"}


def port_key(port: str) -> str:
    """Windows COM names are case-insensitive; Linux device paths are not."""
    return port.casefold() if regex.fullmatch(r"(?i)COM[0-9]+", port) else os.path.normcase(port)


class Channel:
    """One physical connection generation; old sessions never follow a restart."""

    def __init__(self, config: BridgeConfig, writer: Callable[[bytes], int], capacity: int):
        self.config = config
        self.writer = writer
        self.capacity = capacity
        self.condition = threading.Condition()
        self.transaction = threading.Lock()
        self.data = bytearray()
        self.end = 0
        self.state = "starting"
        self.last_rx_at: float | None = None
        self.last_rx_clock = 0.0

    def feed(self, data: bytes) -> None:
        with self.condition:
            if self.state not in {"starting", "running"}:
                return
            self.data.extend(data)
            self.end += len(data)
            if len(self.data) > self.capacity:
                del self.data[: len(self.data) - self.capacity]
            self.last_rx_at = time.time()
            self.last_rx_clock = time.monotonic()
            self.condition.notify_all()

    def set_state(self, state: str) -> None:
        with self.condition:
            self.state = state
            self.condition.notify_all()

    def snapshot(self) -> dict:
        with self.condition:
            return {
                "port": self.config.serial.port,
                "state": self.state,
                "serial": asdict(self.config.serial),
                "telnet_endpoint": (
                    f"{self.config.telnet.host}:{self.config.telnet.port}"
                ),
                "oldest_cursor": self.end - len(self.data),
                "next_cursor": self.end,
                "last_rx_at": self.last_rx_at,
            }


@dataclass
class ShellCommand:
    command_id: str
    start: int
    marker: object
    exit_code: int | None = None
    end: int | None = None


@dataclass
class Session:
    channel: Channel
    cursor: int
    encoding: str
    newline: str
    cancelled: threading.Event = field(default_factory=threading.Event)
    operation: threading.RLock = field(default_factory=threading.RLock)
    write_gate: threading.Lock = field(default_factory=threading.Lock)
    shell_command: ShellCommand | None = None


class SessionHub:
    """Shared by the bridge controllers and MCP, without accessing Qt widgets."""

    def __init__(self, capacity: int = 1024 * 1024):
        if capacity < 1:
            raise ValueError("History capacity must be positive")
        self.capacity = capacity
        self._lock = threading.RLock()
        self._channels: dict[str, Channel] = {}
        self._sessions: dict[str, Session] = {}
        self._closed = False
        self._accepting = True
        self._reservation = threading.local()

    def register(self, config: BridgeConfig, writer: Callable[[bytes], int]) -> Channel:
        with self._lock:
            if self._closed:
                raise RuntimeError("Session service is stopped")
            key = port_key(config.serial.port)
            previous = self._channels.get(key)
            if previous:
                previous.set_state("disconnected")
            channel = Channel(config, writer, self.capacity)
            self._channels[key] = channel
            return channel

    def list_bridges(self) -> list[dict]:
        with self._lock:
            return [channel.snapshot() for channel in self._channels.values()]

    def attach(self, port: str, encoding: str = "utf-8", newline: str = "cr") -> dict:
        if encoding not in ENCODINGS or newline not in NEWLINES:
            raise ValueError("Unsupported encoding or newline")
        with self._lock:
            if self._closed or not self._accepting:
                raise RuntimeError("Session service is stopped")
            channel = self._channels.get(port_key(port))
            if channel is None:
                raise ValueError(f"No bridge for {port}; start it in the desktop application")
            with channel.condition:
                if channel.state != "running":
                    raise ValueError(f"Bridge {port} is not running")
                session = Session(channel, channel.end, encoding, newline)
                session_id = uuid.uuid4().hex
                self._sessions[session_id] = session
                return {
                    **channel.snapshot(), "session_id": session_id,
                    "encoding": encoding, "newline": newline,
                }

    def _session(self, session_id: str) -> Session:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise ValueError("Unknown or detached session; attach to the specified COM port")
        return session

    def detach(self, session_id: str) -> dict:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is not None:
            session.cancelled.set()
            with session.channel.condition:
                session.channel.condition.notify_all()
            # A sender checks cancellation under this gate. Wait for an already
            # started physical write before promising that no more writes occur.
            with session.write_gate:
                pass
            with self._lock:
                self._sessions.pop(session_id, None)
        return {"session_id": session_id, "detached": True, "bridge_stopped": False}

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.suspend()

    def resume(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("Session service is stopped")
            self._accepting = True

    def suspend(self) -> None:
        """Cancel AI sessions while keeping physical bridges and RX history alive."""
        with self._lock:
            self._accepting = False
            ids = list(self._sessions)
        for session_id in ids:
            self.detach(session_id)

    @contextmanager
    def transaction(self, session_id: str):
        """Reserve a COM for a multi-step operation on this worker thread."""
        session = self._session(session_id)
        with self._operation(session, writing=True):
            previous = getattr(self._reservation, "session", None)
            self._reservation.session = session
            try:
                yield session
            finally:
                self._reservation.session = previous

    @contextmanager
    def _operation(self, session: Session, writing: bool = False):
        if not session.operation.acquire(blocking=False):
            raise ValueError("Session busy; wait for its current operation or detach to cancel")
        acquired = False
        try:
            if writing and getattr(self._reservation, "session", None) is not session:
                acquired = session.channel.transaction.acquire(blocking=False)
                if not acquired:
                    raise ValueError("COM port busy with another AI command; do not resend blindly")
            yield
        finally:
            if acquired:
                session.channel.transaction.release()
            session.operation.release()

    @staticmethod
    def _pattern(wait_for: str | None):
        if wait_for is None:
            return None
        if not wait_for or len(wait_for) > 4096:
            raise ValueError("wait_for must contain 1..4096 characters")
        try:
            return regex.compile(wait_for)
        except regex.error as error:
            raise ValueError(f"Invalid wait_for regex: {error}") from error

    @staticmethod
    def _limits(timeout_ms: int, max_bytes: int, idle_ms: int | None = None) -> None:
        if not 0 <= timeout_ms <= 120000:
            raise ValueError("timeout_ms must be between 0 and 120000")
        if not 4 <= max_bytes <= 65536:
            raise ValueError("max_bytes must be between 4 and 65536")
        if idle_ms is not None and not 1 <= idle_ms <= 120000:
            raise ValueError("idle_ms must be between 1 and 120000")

    @staticmethod
    def _encode(session: Session, data: str, mode: str, newline: str | None) -> bytes:
        if mode == "hex":
            if newline not in (None, "none"):
                raise ValueError("Hex data does not accept a newline")
            payload = bytes.fromhex(data)
        elif mode == "text":
            ending = session.newline if newline is None else newline
            if ending not in NEWLINES:
                raise ValueError("Unsupported newline")
            payload = data.encode(session.encoding) + NEWLINES[ending]
        else:
            raise ValueError("mode must be text or hex")
        if not payload or len(payload) > 65536:
            raise ValueError("Payload must contain 1..65536 bytes")
        return payload

    @staticmethod
    def _write(session: Session, payload: bytes, cancel: threading.Event) -> dict:
        with session.write_gate:
            if session.cancelled.is_set() or cancel.is_set():
                return {"completion_reason": "cancelled", "bytes_written": 0}
            if session.channel.state != "running":
                return {"completion_reason": "disconnected", "bytes_written": 0}
            try:
                written = session.channel.writer(payload)
            except Exception as error:
                # The driver may have written a prefix before raising. Never retry.
                return {
                    "completion_reason": "write_error", "bytes_written": None,
                    "error": str(error), "write_outcome_uncertain": True,
                }
            return {
                "completion_reason": "sent" if written == len(payload) else "partial_write",
                "bytes_written": written,
            }

    def _collect(
        self, session: Session, start: int, pattern, timeout_ms: int,
        max_bytes: int, mode: str, idle_ms: int | None, cancel: threading.Event,
        *, advance: bool = True,
        shell: ShellCommand | None = None, clean: bool = False,
    ) -> dict:
        channel = session.channel
        deadline = time.monotonic() + timeout_ms / 1000
        matched = None
        with channel.condition:
            if start < 0 or start > channel.end:
                raise ValueError("Cursor is outside this connection's history")
            while True:
                oldest = channel.end - len(channel.data)
                actual_start = max(start, oldest)
                raw = bytes(channel.data[actual_start - oldest:])
                match_text = raw.decode(session.encoding, "replace")
                if shell is not None:
                    shell_raw = bytes(channel.data[max(shell.start, oldest) - oldest:])
                    if shell.exit_code is None:
                        marker_match = shell.marker.search(shell_raw)
                        if marker_match:
                            shell.exit_code = int(marker_match.group(1))
                            shell.end = max(shell.start, oldest) + marker_match.end()
                    if shell.end is not None:
                        match_text = bytes(channel.data[max(shell.end, oldest) - oldest:]).decode(
                            session.encoding, "replace",
                        )
                reason = None
                if session.cancelled.is_set() or cancel.is_set():
                    reason = "cancelled"
                elif channel.state != "running":
                    reason = "disconnected"
                elif pattern is not None and (shell is None or shell.exit_code is not None):
                    try:
                        match = pattern.search(
                            match_text, timeout=0.05,
                        )
                    except TimeoutError:
                        reason = "pattern_timeout"
                    else:
                        if match:
                            matched = match.group()
                            reason = "matched"
                elif shell is not None and shell.exit_code is not None:
                    reason = "shell_exit"
                elif shell is None and idle_ms is None and (raw or timeout_ms == 0):
                    reason = "available"
                if (
                    reason is None and idle_ms is not None and raw
                    and time.monotonic() - channel.last_rx_clock >= idle_ms / 1000
                ):
                    reason = "idle"
                if reason is None and time.monotonic() >= deadline:
                    reason = "timeout"
                if reason is not None:
                    break
                channel.condition.wait(min(0.05, max(0, deadline - time.monotonic())))

            chunk = raw[:max_bytes]
            if mode == "hex":
                output = chunk.hex(" ")
            else:
                decoder = codecs.getincrementaldecoder(session.encoding)(errors="replace")
                output = decoder.decode(
                    chunk, final=channel.state != "running" and len(chunk) == len(raw),
                )
                pending = decoder.getstate()[0]
                if pending:
                    chunk = chunk[:-len(pending)]
            next_cursor = actual_start + len(chunk)
            if advance:
                session.cursor = next_cursor
            result = {
                "output": output, "mode": mode,
                "completion_reason": reason, "matched": matched,
                "timed_out": reason == "timeout", "disconnected": channel.state != "running",
                "start_cursor": actual_start, "next_cursor": next_cursor,
                "observed_end_cursor": channel.end,
                "truncated": len(raw) > max_bytes,
                "pending": next_cursor < channel.end,
                "dropped_bytes": max(0, oldest - start),
                "last_rx_at": channel.last_rx_at,
                "exit_code": shell.exit_code if shell else None,
            }
            if clean and mode == "text":
                prefix = bytes(channel.data[:actual_start - oldest]).decode(
                    session.encoding, "replace",
                )
                result["clean_output"] = readable_page(prefix, output)
            if shell:
                result.update(
                    command_id=shell.command_id, command_completed=shell.exit_code is not None,
                    prompt_matched=reason == "matched", command_start_cursor=shell.start,
                )
            return result

    def read(
        self, session_id: str, cursor: int | None = None, tail_lines: int | None = None,
        wait_for: str | None = None, timeout_ms: int = 0, max_bytes: int = 16384,
        mode: str = "text", cancel: threading.Event | None = None,
        clean: bool = False, command_id: str | None = None,
    ) -> dict:
        self._limits(timeout_ms, max_bytes)
        if mode not in {"text", "hex"}:
            raise ValueError("mode must be text or hex")
        if tail_lines is not None and (
            not 1 <= tail_lines <= 10000 or cursor is not None or wait_for is not None
        ):
            raise ValueError("tail_lines must be 1..10000, without cursor or wait_for")
        pattern = self._pattern(wait_for)
        session = self._session(session_id)
        with self._operation(session):
            shell = None
            if command_id is not None:
                shell = session.shell_command
                if shell is None or shell.command_id != command_id:
                    raise ValueError(
                        "Unknown command_id; only the latest POSIX command is retained"
                    )
                if tail_lines is not None:
                    raise ValueError("command_id cannot combine with tail_lines")
            with session.channel.condition:
                start = session.cursor if cursor is None else cursor
                if tail_lines is not None:
                    lines = bytes(session.channel.data).splitlines(keepends=True)
                    start = session.channel.end - sum(map(len, lines[-tail_lines:]))
            return self._collect(
                session, start, pattern, timeout_ms, max_bytes, mode, None,
                cancel or threading.Event(), advance=tail_lines is None,
                shell=shell, clean=clean,
            )

    def execute(
        self, session_id: str, command: str, expect: str | None = None,
        timeout_ms: int = 10000, idle_ms: int = 300, max_bytes: int = 16384,
        newline: str | None = None, cancel: threading.Event | None = None,
        execution_mode: str = "raw", clean: bool = False,
    ) -> dict:
        self._limits(timeout_ms, max_bytes, idle_ms)
        pattern = self._pattern(expect)
        session = self._session(session_id)
        if execution_mode not in {"raw", "posix"}:
            raise ValueError("execution_mode must be raw or posix")
        shell = None
        if execution_mode == "posix":
            if any(char in command for char in "\r\n\x00"):
                raise ValueError("POSIX mode accepts one shell command line without CR/LF/NUL")
            if (newline or session.newline) == "none":
                raise ValueError("POSIX mode requires a command newline")
            command_id = uuid.uuid4().hex
            # The complete marker does not appear in input echo. eval runs in a
            # subshell so exit/exec and syntax errors still reach the outer printf.
            command = (
                f"( eval {shlex.quote(command)} ); "
                f"printf '\\n%s%s:%d\\n' '__MCP_' '{command_id}' \"$?\""
            )
            shell = ShellCommand(
                command_id, 0,
                regex.compile(rb"(?:^|\n)__MCP_" + command_id.encode() + rb":([0-9]{1,3})\r?\n"),
            )
        payload = self._encode(session, command, "text", newline)
        cancel = cancel or threading.Event()
        with self._operation(session, writing=True):
            with session.channel.condition:
                start = session.channel.end
            if shell:
                shell.start = start
                session.shell_command = shell
            sent = self._write(session, payload, cancel)
            if sent["completion_reason"] != "sent":
                return {
                    **sent, "next_cursor": start,
                    "command_id": shell.command_id if shell else None,
                }
            result = self._collect(
                session, start, pattern, timeout_ms, max_bytes, "text",
                idle_ms if pattern is None and shell is None else None, cancel,
                shell=shell, clean=clean,
            )
            return {**result, "bytes_written": sent["bytes_written"]}

    def send(
        self, session_id: str, data: str, mode: str = "text", newline: str = "none",
        wait_for: str | None = None, timeout_ms: int = 10000,
        cancel: threading.Event | None = None,
        trigger_command: str | None = None,
    ) -> dict:
        self._limits(timeout_ms, 16384)
        pattern = self._pattern(wait_for)
        session = self._session(session_id)
        payload = self._encode(session, data, mode, newline)
        if trigger_command is not None and pattern is None:
            raise ValueError("trigger_command requires wait_for")
        trigger = (
            self._encode(session, trigger_command, "text", None)
            if trigger_command is not None else None
        )
        cancel = cancel or threading.Event()
        with self._operation(session, writing=True):
            observed = None
            trigger_bytes_written = 0
            if pattern is not None:
                # Arm from the live edge: historical prompts must never trigger TX.
                with session.channel.condition:
                    start = session.channel.end
                if trigger is not None:
                    sent = self._write(session, trigger, cancel)
                    if sent["completion_reason"] != "sent":
                        return {**sent, "phase": "trigger", "next_cursor": start}
                    trigger_bytes_written = sent["bytes_written"]
                observed = self._collect(
                    session, start, pattern, timeout_ms, 16384, "text", None, cancel,
                )
                if observed["completion_reason"] != "matched":
                    return {
                        **observed, "bytes_written": 0,
                        "trigger_bytes_written": trigger_bytes_written,
                    }
            result = self._write(session, payload, cancel)
            return {
                **result, "observation": observed,
                "trigger_bytes_written": trigger_bytes_written,
            }
