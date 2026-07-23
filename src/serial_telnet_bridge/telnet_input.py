"""Per-client normalization of Telnet terminal line endings."""

_CR = 0x0D
_LF = 0x0A
_NUL = 0x00


class TelnetInputNormalizer:
    """Collapse Telnet CR-LF and CR-NUL pairs into one serial CR byte."""

    def __init__(self) -> None:
        self._after_cr = False

    def feed(self, chunk: bytes) -> bytes:
        """Normalize one filtered client-data chunk while retaining pair state."""
        normalized = bytearray()
        for byte in chunk:
            if self._after_cr and byte in (_LF, _NUL):
                self._after_cr = False
                continue
            normalized.append(byte)
            self._after_cr = byte == _CR
        return bytes(normalized)
