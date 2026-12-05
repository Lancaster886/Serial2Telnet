use std::io;

use bytes::Bytes;
use futures_util::{StreamExt, stream::FuturesUnordered};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::{broadcast, mpsc},
    time::timeout,
};

use crate::{CHUNK_SIZE, SerialWrite, WRITE_TIMEOUT};

const MAX_CLIENTS: usize = 64;
const IAC: u8 = 255;
const DONT: u8 = 254;
const DO: u8 = 253;
const WONT: u8 = 252;
const WILL: u8 = 251;
const SB: u8 = 250;
const SE: u8 = 240;
const BINARY: u8 = 0;
const ECHO: u8 = 1;
const SGA: u8 = 3;
const TERMINAL_TYPE: u8 = 24;
const WINDOW_SIZE: u8 = 31;
const LOCAL_OPTIONS: &[u8] = &[ECHO, SGA, BINARY];
const REMOTE_OPTIONS: &[u8] = &[SGA, BINARY, TERMINAL_TYPE, WINDOW_SIZE];

pub(crate) async fn serve(
    listener: TcpListener,
    output: &broadcast::Sender<Bytes>,
    input: mpsc::Sender<SerialWrite>,
    on_count: impl Fn(usize),
) -> io::Result<()> {
    // Keep the connections inside this future so cancelling the bridge drops all sockets.
    let mut clients = FuturesUnordered::new();
    loop {
        tokio::select! {
            connection = listener.accept(), if clients.len() < MAX_CLIENTS => {
                let (socket, _) = connection?;
                clients.push(client(socket, output.subscribe(), input.clone()));
                on_count(clients.len());
            }
            Some(()) = clients.next(), if !clients.is_empty() => on_count(clients.len()),
        }
    }
}

async fn client(
    socket: TcpStream,
    output: broadcast::Receiver<Bytes>,
    input: mpsc::Sender<SerialWrite>,
) {
    // A disconnect or a stalled connection only affects this client.
    let _ = forward(socket, output, input).await;
}

async fn forward(
    mut socket: TcpStream,
    mut output: broadcast::Receiver<Bytes>,
    input: mpsc::Sender<SerialWrite>,
) -> io::Result<()> {
    socket.set_nodelay(true)?;
    let (mut reader, mut writer) = socket.split();
    let (mut codec, initial) = Codec::new();
    timeout(WRITE_TIMEOUT, writer.write_all(&initial)).await??;
    let mut buffer = [0; CHUNK_SIZE];
    loop {
        tokio::select! {
            size = reader.read(&mut buffer) => {
                let size = size?;
                if size == 0 {
                    return Ok(());
                }
                let (serial, reply) = codec.decode(&buffer[..size]);
                if !serial.is_empty() && input.try_send(serial.into()).is_err() {
                    return Ok(());
                }
                if !reply.is_empty() {
                    timeout(WRITE_TIMEOUT, writer.write_all(&reply)).await??;
                }
            }
            data = output.recv() => {
                let Ok(data) = data else { return Ok(()) };
                timeout(WRITE_TIMEOUT, writer.write_all(&data)).await??;
            }
        }
    }
}

pub(crate) fn escape(bytes: &[u8]) -> Bytes {
    if !bytes.contains(&IAC) {
        return Bytes::copy_from_slice(bytes);
    }
    let mut escaped = Vec::with_capacity(bytes.len() + 1);
    for &byte in bytes {
        escaped.push(byte);
        if byte == IAC {
            escaped.push(byte);
        }
    }
    escaped.into()
}

#[derive(Clone, Copy)]
enum ParseState {
    Data,
    Command,
    Option(u8),
    Subnegotiation,
    SubnegotiationCommand,
}

#[derive(Clone, Copy)]
enum OptionState {
    Disabled,
    Requested,
    Enabled,
}

struct Codec {
    state: ParseState,
    after_cr: bool,
    local: [OptionState; 256],
    remote: [OptionState; 256],
}

impl Codec {
    fn new() -> (Self, Vec<u8>) {
        let mut codec = Self {
            state: ParseState::Data,
            after_cr: false,
            local: [OptionState::Disabled; 256],
            remote: [OptionState::Disabled; 256],
        };
        let mut initial = Vec::new();
        for &option in LOCAL_OPTIONS {
            initial.extend([IAC, WILL, option]);
            codec.local[usize::from(option)] = OptionState::Requested;
        }
        for &option in REMOTE_OPTIONS {
            initial.extend([IAC, DO, option]);
            codec.remote[usize::from(option)] = OptionState::Requested;
        }
        (codec, initial)
    }

    fn decode(&mut self, bytes: &[u8]) -> (Vec<u8>, Vec<u8>) {
        let mut data = Vec::with_capacity(bytes.len());
        let mut reply = Vec::new();
        for &byte in bytes {
            self.state = match (self.state, byte) {
                (ParseState::Data, IAC) => ParseState::Command,
                (ParseState::Data, _) | (ParseState::Command, IAC) => {
                    // Keep CR at once for interactive devices, then discard LF/NUL if present.
                    if !(self.after_cr && matches!(byte, b'\n' | 0)) {
                        data.push(byte);
                    }
                    self.after_cr = byte == b'\r';
                    ParseState::Data
                }
                (ParseState::Command, WILL | WONT | DO | DONT) => ParseState::Option(byte),
                (ParseState::Command, SB) => ParseState::Subnegotiation,
                (ParseState::Command, _) => ParseState::Data,
                (ParseState::Option(command), _) => {
                    self.negotiate(command, byte, &mut reply);
                    ParseState::Data
                }
                // Ignore subnegotiation payload rather than buffering unbounded client input.
                (ParseState::Subnegotiation, IAC) => ParseState::SubnegotiationCommand,
                (ParseState::SubnegotiationCommand, SE) => ParseState::Data,
                (ParseState::Subnegotiation | ParseState::SubnegotiationCommand, _) => {
                    ParseState::Subnegotiation
                }
            };
        }
        (data, reply)
    }

    fn negotiate(&mut self, command: u8, option: u8, reply: &mut Vec<u8>) {
        let index = usize::from(option);
        let (state, supported, enable, disable, positive) = match command {
            WILL | WONT => (
                &mut self.remote[index],
                REMOTE_OPTIONS,
                DO,
                DONT,
                command == WILL,
            ),
            DO | DONT => (
                &mut self.local[index],
                LOCAL_OPTIONS,
                WILL,
                WONT,
                command == DO,
            ),
            _ => unreachable!("only negotiation commands reach the option state"),
        };
        if !positive {
            if matches!(*state, OptionState::Enabled) {
                reply.extend([IAC, disable, option]);
            }
            *state = OptionState::Disabled;
        } else if !supported.contains(&option) {
            reply.extend([IAC, disable, option]);
        } else if !matches!(*state, OptionState::Enabled) {
            if matches!(*state, OptionState::Disabled) {
                reply.extend([IAC, enable, option]);
            }
            *state = OptionState::Enabled;
            if command == WILL && option == TERMINAL_TYPE {
                reply.extend([IAC, SB, TERMINAL_TYPE, 1, IAC, SE]); // SEND
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserves_control_keys_and_literal_iac_across_packet_boundaries() {
        let (mut codec, _) = Codec::new();
        assert_eq!(
            codec.decode(b"\t\x08\x7f\x1b[A\r\xff").0,
            b"\t\x08\x7f\x1b[A\r"
        );
        assert_eq!(
            codec.decode(&[WILL, WINDOW_SIZE, b'\n', IAC, IAC, IAC]).0,
            [IAC]
        );
        assert_eq!(codec.decode(&[IAC, b'\r']).0, [IAC, b'\r']);
        assert_eq!(codec.decode(b"\0end").0, b"end");
        assert_eq!(
            &escape(&[IAC, IAC, b'\r', 0])[..],
            &[IAC, IAC, IAC, IAC, b'\r', 0]
        );
    }

    #[test]
    fn negotiates_supported_options_and_never_sends_protocol_bytes_to_serial() {
        let (mut codec, initial) = Codec::new();
        assert!(
            initial
                .chunks(3)
                .any(|command| command == [IAC, WILL, ECHO])
        );
        assert!(
            initial
                .chunks(3)
                .any(|command| command == [IAC, DO, TERMINAL_TYPE])
        );
        assert_eq!(codec.decode(&[IAC, DO, ECHO]), (vec![], vec![]));
        assert_eq!(
            codec.decode(&[IAC, WILL, TERMINAL_TYPE]),
            (vec![], vec![IAC, SB, TERMINAL_TYPE, 1, IAC, SE])
        );
        assert_eq!(codec.decode(&[IAC, WILL, TERMINAL_TYPE]), (vec![], vec![]));
        assert_eq!(
            codec.decode(&[IAC, WILL, 42]),
            (vec![], vec![IAC, DONT, 42])
        );
        assert_eq!(codec.decode(&[IAC, SB, TERMINAL_TYPE, 0, b'x', IAC]).0, []);
        assert_eq!(codec.decode(&[IAC, b'y', IAC, SE, b'z']).0, [b'z']);
    }
}
