"""Conservative readable text projection; never changes raw RX or byte cursors."""


class TerminalText:
    """Strip ANSI CSI/OSC across chunks and normalize CR/CRLF without guessing wraps.

    This is a text filter, not a screen emulator. Cursor movement and backspace
    are discarded; application text is never deleted as presumed command echo.
    """

    def __init__(self):
        self.state = "text"
        self.after_cr = False

    def feed(self, text: str) -> str:
        output = []
        for char in text:
            if self.state == "esc":
                self.state = {"[": "csi", "]": "osc"}.get(char, "text")
                continue
            if self.state == "csi":
                if "@" <= char <= "~":
                    self.state = "text"
                continue
            if self.state in {"osc", "osc_esc"}:
                if char == "\x07" or (self.state == "osc_esc" and char == "\\"):
                    self.state = "text"
                else:
                    self.state = "osc_esc" if char == "\x1b" else "osc"
                continue
            if char == "\x1b":
                self.state = "esc"
            elif char == "\r":
                if not self.after_cr:
                    output.append("\n")
                self.after_cr = True
            elif char == "\n":
                if not self.after_cr:
                    output.append("\n")
                self.after_cr = False
            elif char == "\t" or (ord(char) >= 32 and char != "\x7f"):
                output.append(char)
                self.after_cr = False
        return "".join(output)


def readable_page(prefix: str, text: str) -> str:
    """Replay retained context so paging inside ANSI/CRLF does not leak fragments."""
    view = TerminalText()
    view.feed(prefix)
    return view.feed(text)
