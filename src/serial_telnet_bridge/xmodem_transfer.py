"""XMODEM CRC/checksum adapter over SessionHub, never reopening the COM port."""

import binascii
import time

from .transfers import TransferError, q


class Wire:
    def __init__(self, board, cursor):
        self.board = board
        self.session = board.hub._session(board.sid)
        self.channel = self.session.channel
        self.cursor = cursor

    def read(self, size, timeout=10):
        deadline = time.monotonic() + timeout
        result = bytearray()
        with self.channel.condition:
            while len(result) < size:
                if self.board.cancel.is_set() or self.session.cancelled.is_set():
                    raise TransferError("cancelled")
                oldest = self.channel.end - len(self.channel.data)
                if self.cursor < oldest:
                    raise TransferError("serial_history_overflow")
                if self.channel.state != "running":
                    raise TransferError("serial_disconnected")
                count = min(size - len(result), self.channel.end - self.cursor)
                result.extend(self.channel.data[self.cursor - oldest:self.cursor - oldest + count])
                self.cursor += count
                self.session.cursor = self.cursor
                if len(result) == size:
                    return bytes(result)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TransferError("serial_protocol_timeout")
                self.channel.condition.wait(min(0.05, remaining))

    def send(self, data):
        result = self.board.hub._write(self.session, data, self.board.cancel)
        if result["completion_reason"] != "sent":
            raise TransferError("serial_protocol_write_uncertain", **result)


def trailer(data, crc):
    return binascii.crc_hqx(data, 0).to_bytes(2, "big") if crc else bytes([sum(data) & 255])


def send_file(wire, source):
    # Receiver's startup text may precede its protocol handshake.
    deadline = time.monotonic() + 30
    while True:
        char = wire.read(1)
        if char in {b"C", b"\x15"}:
            break
        if time.monotonic() > deadline:
            raise TransferError("xmodem_handshake_failed")
    crc = char == b"C"
    sequence = 1
    while data := source.read(128):
        data = data.ljust(128, b"\x1a")
        packet = bytes([1, sequence, 255 - sequence]) + data + trailer(data, crc)
        for _ in range(10):
            wire.send(packet)
            reply = wire.read(1)
            if reply == b"\x06":
                break
            if reply != b"\x15":
                raise TransferError("xmodem_unexpected_reply")
        else:
            raise TransferError("xmodem_retry_limit")
        sequence = (sequence + 1) & 255
    wire.send(b"\x04")
    reply = wire.read(1)
    if reply == b"\x15":
        wire.send(b"\x04")
        reply = wire.read(1)
    if reply != b"\x06":
        raise TransferError("xmodem_eot_not_acknowledged")


def receive_file(wire, target, size):
    wire.send(b"C")
    sequence, written, failures = 1, 0, 0
    while True:
        start = wire.read(1)
        if start == b"\x04":
            wire.send(b"\x06")
            if written != size:
                raise TransferError("xmodem_size_mismatch")
            return
        if start not in {b"\x01", b"\x02"}:
            raise TransferError("xmodem_invalid_packet")
        length = 128 if start == b"\x01" else 1024
        packet = wire.read(length + 4)
        number, inverse = packet[:2]
        data = packet[2:-2]
        if number + inverse != 255 or packet[-2:] != trailer(data, True):
            failures += 1
            if failures > 10:
                raise TransferError("xmodem_crc_retry_limit")
            wire.send(b"\x15")
            continue
        if number == sequence:
            if written >= size:
                raise TransferError("xmodem_excess_data")
            data = data[:size - written]
            target.write(data)
            written += len(data)
            sequence = (sequence + 1) & 255
        elif number != (sequence - 1) & 255:
            raise TransferError("xmodem_sequence_error")
        wire.send(b"\x06")


def transfer(board, direction, local, remote, size, command):
    import uuid

    session = board.hub._session(board.sid)
    with session.channel.condition:
        start = session.channel.end
    token = uuid.uuid4().hex
    marker = "STB_MODEM_" + token
    # Startup and completion markers are produced, never contiguous in command echo.
    command = (
        f"printf '\\n%s%s\\n' STB_MODEM_ {q(token)}; "
        + f"{command} {q(remote)}"
        + f"; printf '\\n%s%s:%d\\n' STB_END_ {q(token)} \"$?\""
    )
    board.safe = False
    wire = Wire(board, start)
    wire.send(board.hub._encode(session, command, "text", None))
    buffer = bytearray()
    while not buffer.endswith((marker + "\r\n").encode()) and not buffer.endswith(
        (marker + "\n").encode()
    ):
        buffer.extend(wire.read(1))
        if len(buffer) > 8192:
            raise TransferError("xmodem_start_marker_missing")
    if direction == "to_board":
        with local.open("rb") as source:
            send_file(wire, source)
    else:
        with local.open("xb") as target:
            receive_file(wire, target, size)
    result = board.hub.read(
        board.sid, cursor=wire.cursor, wait_for=r"(?:^|\n)STB_END_" + token + r":0\r?\n",
        timeout_ms=10000, cancel=board.cancel,
    )
    if result["completion_reason"] != "matched":
        raise TransferError("xmodem_receiver_exit_uncertain")
    board.safe = True
    if direction == "to_board":
        # XMODEM pads its last block, so trim to the independently known source size.
        trimmed = remote + ".trim"
        board.run(f"dd if={q(remote)} of={q(trimmed)} bs=1 count={size} 2>/dev/null "
                  f"&& mv {q(trimmed)} {q(remote)}")
