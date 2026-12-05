use std::collections::VecDeque;

use encoding_rs::{Decoder, UTF_8};

const MAX_LINES: usize = 5_000;
const MAX_LINE_BYTES: usize = 4_096;

#[derive(Default)]
enum Escape {
    #[default]
    Text,
    Esc,
    Csi,
    Osc,
    OscEsc,
}

pub(crate) struct Terminal {
    decoder: Decoder,
    escape: Escape,
    after_cr: bool,
    lines: VecDeque<String>,
    tail: String,
}

impl Default for Terminal {
    fn default() -> Self {
        Self {
            decoder: UTF_8.new_decoder_without_bom_handling(),
            escape: Escape::Text,
            after_cr: false,
            lines: VecDeque::new(),
            tail: String::new(),
        }
    }
}

impl Terminal {
    pub(crate) fn count(&self) -> usize {
        self.lines.len() + 1
    }

    pub(crate) fn line(&self, index: usize) -> &str {
        self.lines.get(index).unwrap_or(&self.tail)
    }

    pub(crate) fn clear(&mut self) {
        self.lines.clear();
        self.tail.clear();
    }

    pub(crate) fn contents(&self) -> String {
        let mut text = String::new();
        for line in &self.lines {
            text.push_str(line);
            text.push('\n');
        }
        text.push_str(&self.tail);
        text
    }

    pub(crate) fn skip(&mut self, message: &str) {
        // Missing bytes invalidate any partial UTF-8 or escape sequence.
        self.decoder = UTF_8.new_decoder_without_bom_handling();
        self.escape = Escape::Text;
        self.after_cr = false;
        if !self.tail.is_empty() {
            self.newline();
        }
        self.tail.push_str(message);
        self.newline();
    }

    pub(crate) fn feed(&mut self, bytes: &[u8], last: bool) {
        let mut decoded =
            String::with_capacity(self.decoder.max_utf8_buffer_length(bytes.len()).unwrap());
        let (result, read, _) = self.decoder.decode_to_string(bytes, &mut decoded, last);
        debug_assert_eq!(result, encoding_rs::CoderResult::InputEmpty);
        debug_assert_eq!(read, bytes.len());
        for character in decoded.chars() {
            self.escape = match (&self.escape, character) {
                (Escape::Esc, '[') => Escape::Csi,
                (Escape::Esc, ']') => Escape::Osc,
                (Escape::Esc, _) | (Escape::Csi, '@'..='~') => Escape::Text,
                (Escape::Csi, _) => Escape::Csi,
                (Escape::OscEsc, '\\') | (Escape::Osc | Escape::OscEsc, '\x07') => Escape::Text,
                (Escape::Osc | Escape::OscEsc, '\x1b') => Escape::OscEsc,
                (Escape::Osc | Escape::OscEsc, _) => Escape::Osc,
                (Escape::Text, '\x1b') => Escape::Esc,
                (Escape::Text, character) => {
                    match character {
                        '\n' if self.after_cr => (),
                        '\r' | '\n' => self.newline(),
                        '\t' => self.tail.push_str("    "),
                        character if !character.is_control() => self.tail.push(character),
                        _ => (),
                    }
                    self.after_cr = character == '\r';
                    if self.tail.len() >= MAX_LINE_BYTES {
                        self.newline();
                    }
                    Escape::Text
                }
            };
        }
    }

    fn newline(&mut self) {
        self.lines.push_back(std::mem::take(&mut self.tail));
        if self.lines.len() > MAX_LINES {
            self.lines.pop_front();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Terminal;

    #[test]
    fn displays_split_utf8_and_crlf_without_ansi_sequences() {
        let mut terminal = Terminal::default();
        let character = "串".as_bytes();
        terminal.feed(&character[..2], false);
        terminal.feed(&character[2..], false);
        terminal.feed(b"\r\x1b[", false);
        terminal.feed(b"31m\nnext\xff", true);
        assert_eq!(terminal.contents(), "串\nnext�");
    }
}
