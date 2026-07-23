"""Tests for per-client terminal newline normalization."""

import pytest

from serial_telnet_bridge.telnet_input import TelnetInputNormalizer


@pytest.mark.parametrize(
    ("received", "expected"),
    [
        (b"pwd\r\n", b"pwd\r"),
        (b"pwd\r\x00", b"pwd\r"),
        (b"pwd\r", b"pwd\r"),
        (b"pwd\n", b"pwd\n"),
    ],
)
def test_normalizes_terminal_line_endings(received: bytes, expected: bytes) -> None:
    normalizer = TelnetInputNormalizer()

    assert normalizer.feed(received) == expected


def test_suppresses_lf_split_from_preceding_cr() -> None:
    normalizer = TelnetInputNormalizer()

    assert normalizer.feed(b"pwd\r") == b"pwd\r"
    assert normalizer.feed(b"\n") == b""


def test_cr_followed_by_ordinary_byte_across_chunks_preserves_both() -> None:
    normalizer = TelnetInputNormalizer()

    assert normalizer.feed(b"pwd\r") == b"pwd\r"
    assert normalizer.feed(b"x") == b"x"


def test_preserves_other_binary_data() -> None:
    normalizer = TelnetInputNormalizer()
    binary_data = b"\x00\x01\x02\x7f\x80\xfe\xff"

    assert normalizer.feed(binary_data) == binary_data


def test_normalizer_instances_keep_independent_pending_state() -> None:
    first = TelnetInputNormalizer()
    second = TelnetInputNormalizer()

    assert first.feed(b"first\r") == b"first\r"
    assert second.feed(b"\nsecond") == b"\nsecond"
    assert first.feed(b"\n") == b""
