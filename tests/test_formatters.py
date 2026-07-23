from __future__ import annotations

import pytest

from serial_telnet_bridge.formatters import TerminalDecoder, format_byte_count


@pytest.mark.parametrize(
    ("size", "expected"),
    [(0, "0 B"), (999, "999 B"), (1024, "1.0 KB"), (1572864, "1.5 MB")],
)
def test_format_byte_count_uses_binary_units(size: int, expected: str) -> None:
    assert format_byte_count(size) == expected


def test_format_byte_count_rejects_negative_values() -> None:
    with pytest.raises(ValueError):
        format_byte_count(-1)


def test_terminal_decoder_preserves_a_split_utf8_character() -> None:
    decoder = TerminalDecoder()

    assert decoder.feed("你好".encode()[:2]) == ""
    assert decoder.feed("你好".encode()[2:]) == "你好"
    assert decoder.flush() == ""


def test_terminal_decoder_replaces_invalid_input_without_raising() -> None:
    decoder = TerminalDecoder()

    assert decoder.feed(b"ok\xff") == "ok\ufffd"
    assert decoder.flush() == ""
