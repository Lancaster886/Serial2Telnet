from serial_telnet_bridge.terminal_text import TerminalText, readable_page


def test_filter_preserves_text_and_normalizes_real_board_echo():
    view = TerminalText()
    assert view.feed("command\r\r\nnext\r\n\x1b[32mready\x1b[0m\x03") == "command\nnext\nready"


def test_all_page_boundaries_preserve_ansi_osc_and_crlf():
    text = "a\r\r\nb\x1b[31m红\x1b[0m\x1b]0;title\x1b\\c\r\nd"
    expected = TerminalText().feed(text)
    for offset in range(len(text) + 1):
        assert readable_page("", text[:offset]) + readable_page(
            text[:offset], text[offset:],
        ) == expected
