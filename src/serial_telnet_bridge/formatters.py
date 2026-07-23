"""Small helpers for presenting bridge data in the user interface."""

from __future__ import annotations

import codecs


def format_byte_count(size: int) -> str:
    """Return a binary-unit representation of a non-negative byte count."""
    if size < 0:
        raise ValueError("size must not be negative")

    units = ("B", "KB", "MB", "GB", "TB", "PB")
    value = float(size)
    unit_index = 0
    while value >= 1024 and unit_index < len(units) - 1:
        value /= 1024
        unit_index += 1

    if unit_index == 0:
        return f"{size} B"
    return f"{value:.1f} {units[unit_index]}"


class TerminalDecoder:
    """Decode terminal bytes without losing UTF-8 characters split across reads."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def feed(self, data: bytes) -> str:
        """Decode a received chunk while retaining incomplete trailing UTF-8 bytes."""
        return self._decoder.decode(data, final=False)

    def flush(self) -> str:
        """Emit a replacement character for any unfinished UTF-8 input."""
        return self._decoder.decode(b"", final=True)
