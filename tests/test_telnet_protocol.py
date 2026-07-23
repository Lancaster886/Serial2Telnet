from serial_telnet_bridge.telnet_protocol import TelnetProtocolParser, escape_outgoing

IAC = b"\xff"
WILL = b"\xfb"
WONT = b"\xfc"
DO = b"\xfd"
DONT = b"\xfe"
SB = b"\xfa"
SE = b"\xf0"


def test_passes_ascii_and_arbitrary_binary_data_unchanged() -> None:
    parser = TelnetProtocolParser()

    result = parser.feed(b"hello\x00\x01\x7f\x80\xfe")

    assert result.data == b"hello\x00\x01\x7f\x80\xfe"
    assert result.response == b""


def test_do_replies_wont_without_serial_data() -> None:
    parser = TelnetProtocolParser()

    result = parser.feed(IAC + DO + b"\x01")

    assert result.data == b""
    assert result.response == IAC + WONT + b"\x01"


def test_will_replies_dont_without_serial_data() -> None:
    parser = TelnetProtocolParser()

    result = parser.feed(IAC + WILL + b"\x03")

    assert result.data == b""
    assert result.response == IAC + DONT + b"\x03"


def test_wont_and_dont_are_filtered_without_responses() -> None:
    parser = TelnetProtocolParser()

    result = parser.feed(IAC + WONT + b"\x01" + IAC + DONT + b"\x03")

    assert result.data == b""
    assert result.response == b""


def test_doubled_iac_becomes_one_data_byte() -> None:
    parser = TelnetProtocolParser()

    result = parser.feed(b"a" + IAC + IAC + b"b")

    assert result.data == b"a\xffb"
    assert result.response == b""


def test_filters_a_complete_subnegotiation() -> None:
    parser = TelnetProtocolParser()

    result = parser.feed(b"a" + IAC + SB + b"\x18ignored" + IAC + SE + b"b")

    assert result.data == b"ab"
    assert result.response == b""


def test_filters_subnegotiation_split_across_feeds_and_keeps_escaped_iac_inside() -> None:
    parser = TelnetProtocolParser()

    first = parser.feed(b"a" + IAC + SB + b"\x18x" + IAC)
    second = parser.feed(IAC + b"y" + IAC)
    third = parser.feed(SE + b"b")

    assert first.data == b"a"
    assert first.response == b""
    assert second.data == b""
    assert second.response == b""
    assert third.data == b"b"
    assert third.response == b""


def test_handles_iac_then_split_do_option_and_preserves_data_suffix() -> None:
    parser = TelnetProtocolParser()

    first = parser.feed(b"a" + IAC)
    second = parser.feed(DO + b"\x05z")

    assert first.data == b"a"
    assert first.response == b""
    assert second.data == b"z"
    assert second.response == IAC + WONT + b"\x05"


def test_mixed_data_and_commands_preserves_only_serial_data() -> None:
    parser = TelnetProtocolParser()

    result = parser.feed(
        b"a" + IAC + DO + b"\x01" + b"b" + IAC + IAC + b"c" + IAC + WILL + b"\x03" + b"d"
    )

    assert result.data == b"ab\xffcd"
    assert result.response == IAC + WONT + b"\x01" + IAC + DONT + b"\x03"


def test_handles_continuous_iac_commands() -> None:
    parser = TelnetProtocolParser()

    result = parser.feed(IAC + DO + b"\x01" + IAC + WILL + b"\x03" + IAC + WONT + b"\x02")

    assert result.data == b""
    assert result.response == IAC + WONT + b"\x01" + IAC + DONT + b"\x03"


def test_incomplete_commands_wait_for_later_data() -> None:
    parser = TelnetProtocolParser()

    incomplete_iac = parser.feed(IAC)
    incomplete_do = parser.feed(DO)
    completed = parser.feed(b"\x01")

    assert incomplete_iac.data == b""
    assert incomplete_iac.response == b""
    assert incomplete_do.data == b""
    assert incomplete_do.response == b""
    assert completed.data == b""
    assert completed.response == IAC + WONT + b"\x01"


def test_escape_outgoing_doubles_every_iac_byte() -> None:
    assert escape_outgoing(b"a\xffb\xff") == b"a\xff\xffb\xff\xff"


def test_parser_instances_keep_independent_state() -> None:
    first_parser = TelnetProtocolParser()
    second_parser = TelnetProtocolParser()

    first_pending = first_parser.feed(IAC)
    second_result = second_parser.feed(b"x" + IAC + IAC + b"y")
    first_completed = first_parser.feed(IAC)

    assert first_pending.data == b""
    assert first_pending.response == b""
    assert second_result.data == b"x\xffy"
    assert second_result.response == b""
    assert first_completed.data == b"\xff"
    assert first_completed.response == b""
