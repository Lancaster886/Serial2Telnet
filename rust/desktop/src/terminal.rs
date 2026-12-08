use std::collections::VecDeque;

use eframe::egui::{Event, ImeEvent, Key};
use encoding_rs::{Decoder, UTF_8};

/// Consume only terminal keystrokes, preserving their original order within a frame.
pub(crate) fn take_input(events: &mut Vec<Event>) -> Vec<u8> {
    let mut bytes = Vec::new();
    events.retain(|event| {
        let data: &[u8] = match event {
            Event::Text(text) | Event::Ime(ImeEvent::Commit(text)) => text.as_bytes(),
            Event::Paste(text) => {
                bytes.extend(text.replace("\r\n", "\n").replace('\n', "\r").bytes());
                return false;
            }
            // egui-winit delivers Ctrl+C and Ctrl+X as clipboard events instead of keys.
            Event::Copy => b"\x03",
            Event::Cut => b"\x18",
            Event::Key {
                key,
                pressed: true,
                modifiers,
                ..
            } if modifiers.ctrl && !modifiers.alt => {
                let name = key.name().as_bytes();
                if let [letter @ b'A'..=b'Z'] = name {
                    bytes.push(letter - b'A' + 1);
                    return false;
                }
                return true;
            }
            Event::Key {
                key,
                pressed: true,
                modifiers,
                ..
            } if !modifiers.command && !modifiers.alt => match key {
                Key::Enter => b"\r",
                Key::Backspace => b"\x7f",
                Key::Tab => b"\t",
                Key::Escape => b"\x1b",
                Key::ArrowUp => b"\x1b[A",
                Key::ArrowDown => b"\x1b[B",
                Key::ArrowRight => b"\x1b[C",
                Key::ArrowLeft => b"\x1b[D",
                Key::Home => b"\x1b[H",
                Key::End => b"\x1b[F",
                Key::Delete => b"\x1b[3~",
                _ => return true,
            },
            _ => return true,
        };
        bytes.extend_from_slice(data);
        false
    });
    bytes
}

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
    // Byte offset of the cursor in the current UTF-8 line.
    column: usize,
    lines: VecDeque<String>,
    tail: String,
}

impl Default for Terminal {
    fn default() -> Self {
        Self {
            decoder: UTF_8.new_decoder_without_bom_handling(),
            escape: Escape::Text,
            column: 0,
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

    pub(crate) fn cursor_column(&self) -> usize {
        self.tail[..self.column].chars().count()
    }

    pub(crate) fn clear(&mut self) {
        self.lines.clear();
        self.tail.clear();
        self.column = 0;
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
                        '\r' => self.column = 0,
                        '\n' => self.newline(),
                        '\x08' => {
                            self.column = self.tail[..self.column]
                                .char_indices()
                                .next_back()
                                .map_or(0, |(i, _)| i)
                        }
                        '\t' => {
                            for _ in 0..4 {
                                self.put(' ');
                            }
                        }
                        character if !character.is_control() => self.put(character),
                        _ => (),
                    }
                    if self.tail.len() >= MAX_LINE_BYTES {
                        self.newline();
                    }
                    Escape::Text
                }
            };
        }
    }

    fn put(&mut self, character: char) {
        if self.column == self.tail.len() {
            self.tail.push(character);
        } else {
            let old = self.tail[self.column..].chars().next().unwrap();
            let mut encoded = [0; 4];
            self.tail.replace_range(
                self.column..self.column + old.len_utf8(),
                character.encode_utf8(&mut encoded),
            );
        }
        self.column += character.len_utf8();
    }

    fn newline(&mut self) {
        self.column = 0;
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

    #[test]
    fn displays_remote_backspace_and_carriage_return_without_local_echo() {
        let mut terminal = Terminal::default();
        terminal.feed("echo 串\x08 \x08口\r\n123\r45".as_bytes(), false);
        assert_eq!(terminal.contents(), "echo 口\n453");
    }
}
