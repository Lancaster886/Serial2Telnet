"""Incremental byte-level Telnet command filtering and negotiation rejection."""

from dataclasses import dataclass

IAC = 0xFF
WILL = 0xFB
WONT = 0xFC
DO = 0xFD
DONT = 0xFE
SB = 0xFA
SE = 0xF0

_DATA = "data"
_IAC = "iac"
_NEGOTIATION = "negotiation"
_SUBNEGOTIATION = "subnegotiation"
_SUBNEGOTIATION_IAC = "subnegotiation_iac"


@dataclass(frozen=True, slots=True)
class ParseResult:
    """Serial data and Telnet negotiation response produced by one feed."""

    data: bytes
    response: bytes


class TelnetProtocolParser:
    """Filter Telnet commands while preserving serial bytes across partial feeds."""

    def __init__(self) -> None:
        self._state = _DATA
        self._command: int | None = None

    def feed(self, chunk: bytes) -> ParseResult:
        """Process *chunk* and return serial data plus required Telnet refusals."""
        data = bytearray()
        response = bytearray()

        for byte in chunk:
            if self._state == _DATA:
                if byte == IAC:
                    self._state = _IAC
                else:
                    data.append(byte)
            elif self._state == _IAC:
                self._process_iac_byte(byte, data)
            elif self._state == _NEGOTIATION:
                self._complete_negotiation(byte, response)
            elif self._state == _SUBNEGOTIATION:
                if byte == IAC:
                    self._state = _SUBNEGOTIATION_IAC
            elif byte == IAC:
                self._state = _SUBNEGOTIATION
            elif byte == SE:
                self._state = _DATA
            else:
                self._state = _SUBNEGOTIATION

        return ParseResult(data=bytes(data), response=bytes(response))

    def _process_iac_byte(self, byte: int, data: bytearray) -> None:
        if byte == IAC:
            data.append(IAC)
            self._state = _DATA
        elif byte in (WILL, WONT, DO, DONT):
            self._command = byte
            self._state = _NEGOTIATION
        elif byte == SB:
            self._state = _SUBNEGOTIATION
        else:
            self._state = _DATA

    def _complete_negotiation(self, option: int, response: bytearray) -> None:
        if self._command == DO:
            response.extend((IAC, WONT, option))
        elif self._command == WILL:
            response.extend((IAC, DONT, option))
        self._command = None
        self._state = _DATA


def escape_outgoing(data: bytes) -> bytes:
    """Quote Telnet IAC bytes in serial data sent to a Telnet client."""
    return data.replace(bytes((IAC,)), bytes((IAC, IAC)))
