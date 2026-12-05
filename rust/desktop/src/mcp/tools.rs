use std::{
    collections::HashMap,
    fmt::Write as _,
    io,
    sync::{Arc, Mutex},
    time::Duration,
};

use bridge_core::{BridgeConnection, BridgeState, Output, SerialAccess};
use regex::Regex;
use rmcp::{
    ServerHandler,
    handler::server::{router::tool::ToolRouter, wrapper::Parameters},
    model::{CallToolResult, ServerCapabilities, ServerConfig},
    schemars::{self, JsonSchema},
    tool, tool_router,
};
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::{
    sync::{Mutex as AsyncMutex, watch},
    time::{self, Instant},
};
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use super::Bridges;

const MAX_SESSIONS: usize = 128;
const MAX_BYTES: usize = 65_536;

pub(super) struct Hub {
    bridges: Bridges,
    cancel: CancellationToken,
    sessions: Mutex<HashMap<String, Arc<Session>>>,
}

struct Session {
    bridge: BridgeConnection,
    access: SerialAccess,
    cursor: AsyncMutex<u64>,
    encoding: Encoding,
    newline: Newline,
}

impl Hub {
    pub(super) fn new(bridges: Bridges, cancel: CancellationToken) -> Self {
        Self {
            bridges,
            cancel,
            sessions: Mutex::default(),
        }
    }

    pub(super) async fn close(&self) {
        self.cancel.cancel();
        let sessions = std::mem::take(&mut *self.sessions.lock().unwrap());
        for session in sessions.into_values() {
            session.access.close().await;
        }
    }

    fn session(&self, id: &str) -> Option<Arc<Session>> {
        self.sessions.lock().unwrap().get(id).cloned()
    }
}

#[derive(Clone)]
pub(super) struct SerialTools {
    hub: Arc<Hub>,
    tool_router: ToolRouter<Self>,
}

impl SerialTools {
    pub(super) fn new(hub: Arc<Hub>) -> Self {
        Self {
            hub,
            tool_router: Self::tool_router(),
        }
    }
}

#[rmcp::tool_handler(router = self.tool_router)]
impl ServerHandler for SerialTools {
    fn get_info(&self) -> ServerConfig {
        ServerConfig::new(ServerCapabilities::builder().enable_tools().build())
            .with_instructions("Ask the user which serial port to operate. Attach only to its running bridge. Read between writes, never retry an uncertain write, and detach before handing control back to the user. Detach does not stop programs on the device.")
    }
}

#[derive(Clone, Copy, Default, Deserialize, JsonSchema)]
#[serde(rename_all = "lowercase")]
enum Encoding {
    #[default]
    #[serde(rename = "utf-8")]
    Utf8,
    Ascii,
    #[serde(rename = "latin-1")]
    Latin1,
}

impl Encoding {
    fn decode(self, data: &[u8]) -> String {
        match self {
            Self::Utf8 => String::from_utf8_lossy(data).into_owned(),
            Self::Ascii => data
                .iter()
                .map(|&byte| {
                    if byte.is_ascii() {
                        char::from(byte)
                    } else {
                        '�'
                    }
                })
                .collect(),
            Self::Latin1 => data.iter().map(|&byte| char::from(byte)).collect(),
        }
    }

    fn encode(self, text: &str) -> Result<Vec<u8>, &'static str> {
        match self {
            Self::Utf8 => Ok(text.as_bytes().to_vec()),
            Self::Ascii if text.is_ascii() => Ok(text.as_bytes().to_vec()),
            Self::Ascii => Err("text cannot be represented in ASCII"),
            Self::Latin1 => text
                .chars()
                .map(|character| {
                    u8::try_from(character).map_err(|_| "text cannot be represented in Latin-1")
                })
                .collect(),
        }
    }
}

#[derive(Clone, Copy, Default, Deserialize, JsonSchema)]
#[serde(rename_all = "lowercase")]
enum Newline {
    None,
    #[default]
    Cr,
    Lf,
    Crlf,
}

impl Newline {
    fn bytes(self) -> &'static [u8] {
        match self {
            Self::None => b"",
            Self::Cr => b"\r",
            Self::Lf => b"\n",
            Self::Crlf => b"\r\n",
        }
    }
}

#[derive(Clone, Copy, Default, Deserialize, JsonSchema)]
#[serde(rename_all = "lowercase")]
enum Mode {
    #[default]
    Text,
    Hex,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Attach {
    port: String,
    #[serde(default)]
    encoding: Encoding,
    #[serde(default)]
    newline: Newline,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Read {
    session_id: String,
    cursor: Option<u64>,
    tail_lines: Option<usize>,
    wait_for: Option<String>,
    timeout_ms: Option<u64>,
    max_bytes: Option<usize>,
    #[serde(default)]
    mode: Mode,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct SendArgs {
    session_id: String,
    data: String,
    #[serde(default)]
    mode: Mode,
    newline: Option<Newline>,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct Execute {
    session_id: String,
    command: String,
    expect: Option<String>,
    timeout_ms: Option<u64>,
    idle_ms: Option<u64>,
    max_bytes: Option<usize>,
    newline: Option<Newline>,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct SessionId {
    session_id: String,
}

#[tool_router]
impl SerialTools {
    #[tool(
        description = "List local serial ports and bridge states. Ask the user which port to attach."
    )]
    async fn serial_list(&self) -> CallToolResult {
        let ports = match tokio::task::spawn_blocking(bridge_core::available_ports).await {
            Ok(Ok(ports)) => ports,
            Ok(Err(error)) => return failure("enumeration_error", error),
            Err(error) => return failure("enumeration_error", error),
        };
        let ports: Vec<_> = ports.into_iter().map(|port| json!({ "port": port.port_name, "description": format!("{:?}", port.port_type) })).collect();
        let bridges: Vec<_> = self
            .hub
            .bridges
            .read()
            .unwrap()
            .iter()
            .map(|bridge| {
                let config = bridge.config();
                let status = bridge.status();
                let (state, address, error) = match &status.state {
                    BridgeState::Starting => ("starting", config.listen, None),
                    BridgeState::Running(address) => ("running", *address, None),
                    BridgeState::Stopping => ("stopping", config.listen, None),
                    BridgeState::Stopped => ("stopped", config.listen, None),
                    BridgeState::Failed(error) => ("failed", config.listen, Some(error)),
                };
                json!({ "port": config.device, "baudrate": config.baud_rate, "state": state,
                "telnet_host": address.ip(), "telnet_port": address.port(), "error": error,
                "rx_bytes": status.rx_bytes, "tx_bytes": status.tx_bytes })
            })
            .collect();
        CallToolResult::structured(json!({ "ports": ports, "bridges": bridges }))
    }

    #[tool(
        description = "Attach to an explicitly selected, running serial bridge. Does not open a port. Defaults: UTF-8 and CR."
    )]
    fn serial_attach(&self, Parameters(args): Parameters<Attach>) -> CallToolResult {
        let bridge = self
            .hub
            .bridges
            .read()
            .unwrap()
            .iter()
            .find(|bridge| {
                let device = &bridge.config().device;
                let matches = if cfg!(windows) {
                    device.eq_ignore_ascii_case(&args.port)
                } else {
                    device == &args.port
                };
                matches && matches!(bridge.status().state, BridgeState::Running(_))
            })
            .cloned();
        let Some(bridge) = bridge else {
            return failure(
                "disconnected",
                "start this serial bridge in the desktop app first",
            );
        };
        let mut sessions = self.hub.sessions.lock().unwrap();
        if self.hub.cancel.is_cancelled() || bridge.cancellation().is_cancelled() {
            return failure("disconnected", "bridge or MCP service is stopping");
        }
        // Keep disconnected sessions until pressure so existing callers can receive a disconnect result.
        if sessions.len() >= MAX_SESSIONS {
            sessions.retain(|_, session| !session.bridge.cancellation().is_cancelled());
        }
        if sessions.len() >= MAX_SESSIONS {
            return failure(
                "busy",
                "too many attached serial sessions; detach an unused session",
            );
        }
        let id = Uuid::new_v4().to_string();
        let cursor = bridge.status().rx_bytes;
        let port = bridge.config().device.clone();
        sessions.insert(
            id.clone(),
            Arc::new(Session {
                bridge,
                cursor: AsyncMutex::new(cursor),
                access: SerialAccess::new(&self.hub.cancel),
                encoding: args.encoding,
                newline: args.newline,
            }),
        );
        CallToolResult::structured(json!({ "session_id": id, "port": port, "cursor": cursor }))
    }

    #[tool(
        description = "Read serial output by byte cursor, or tail recent lines. Optionally wait for a regex. Reads never consume Telnet output."
    )]
    async fn serial_read(&self, Parameters(args): Parameters<Read>) -> CallToolResult {
        let Some(session) = self.hub.session(&args.session_id) else {
            return invalid_session();
        };
        let wait = match Wait::new(
            args.wait_for.as_deref(),
            args.timeout_ms.unwrap_or(0),
            args.max_bytes,
        ) {
            Ok(wait) => wait,
            Err(error) => return failure("invalid_argument", error),
        };
        if let Some(lines) = args.tail_lines {
            if !(1..=10_000).contains(&lines) || args.cursor.is_some() || wait.pattern.is_some() {
                return failure(
                    "invalid_argument",
                    "tail_lines must be 1–10000 and cannot be combined with cursor or wait_for",
                );
            }
            let mut output = session.bridge.output_since(0);
            let skip = output
                .bytes
                .strip_suffix(b"\n")
                .unwrap_or(&output.bytes)
                .iter()
                .enumerate()
                .rev()
                .filter(|&(_, byte)| *byte == b'\n')
                .nth(lines - 1)
                .map_or(0, |(position, _)| position + 1);
            output.bytes.drain(..skip);
            output.start += skip as u64;
            let start = output.start;
            return output_result(
                &session,
                output,
                start,
                wait.max_bytes,
                args.mode,
                "available",
                None,
            )
            .0;
        }
        let mut cursor = if args.cursor.is_none() {
            match session.cursor.try_lock() {
                Ok(cursor) => Some(cursor),
                Err(_) => return failure("busy", "another incremental read is active"),
            }
        } else {
            None
        };
        let offset = args
            .cursor
            .unwrap_or_else(|| **cursor.as_ref().expect("implicit cursor"));
        if offset > session.bridge.status().rx_bytes {
            return failure("invalid_argument", "cursor is beyond the RX stream");
        }
        let (output, reason) = wait
            .collect(&session, offset, session.bridge.rx_updates(), None)
            .await;
        let (result, next) = output_result(
            &session,
            output,
            offset,
            wait.max_bytes,
            args.mode,
            reason,
            None,
        );
        if let Some(cursor) = &mut cursor {
            **cursor = next;
        }
        result
    }

    #[tool(
        description = "Send text or hexadecimal bytes once to an attached serial bridge. A host write is not a device acknowledgement."
    )]
    async fn serial_send(&self, Parameters(args): Parameters<SendArgs>) -> CallToolResult {
        let Some(session) = self.hub.session(&args.session_id) else {
            return invalid_session();
        };
        let newline = args.newline.unwrap_or(Newline::None);
        let data = match encode(&session, &args.data, args.mode, newline) {
            Ok(data) => data,
            Err(error) => return failure("invalid_argument", error),
        };
        let Some(operation) = session.bridge.try_operation() else {
            return busy();
        };
        match operation.write(data, &session.access).await {
            Ok(size) => CallToolResult::structured(
                json!({ "completion_reason": "sent", "bytes_written": size }),
            ),
            Err(error) => write_failure(error),
        }
    }

    #[tool(
        description = "Send one raw command and collect subsequent serial output until regex, idle, or timeout. Never retries and does not infer shell exit status."
    )]
    async fn serial_execute(&self, Parameters(args): Parameters<Execute>) -> CallToolResult {
        let Some(session) = self.hub.session(&args.session_id) else {
            return invalid_session();
        };
        let wait = match Wait::new(
            args.expect.as_deref(),
            args.timeout_ms.unwrap_or(10_000),
            args.max_bytes,
        ) {
            Ok(wait) => wait,
            Err(error) => return failure("invalid_argument", error),
        };
        let idle_ms = args.idle_ms.unwrap_or(300);
        if !(1..=120_000).contains(&idle_ms) {
            return failure("invalid_argument", "idle_ms must be between 1 and 120000");
        }
        let data = match encode(
            &session,
            &args.command,
            Mode::Text,
            args.newline.unwrap_or(session.newline),
        ) {
            Ok(data) => data,
            Err(error) => return failure("invalid_argument", error),
        };
        let Some(operation) = session.bridge.try_operation() else {
            return busy();
        };
        let updates = session.bridge.rx_updates();
        let start = session.bridge.status().rx_bytes;
        let size = match operation.write(data, &session.access).await {
            Ok(size) => size,
            Err(error) => return write_failure(error),
        };
        let (output, reason) = wait
            .collect(
                &session,
                start,
                updates,
                Some(Duration::from_millis(idle_ms)),
            )
            .await;
        output_result(
            &session,
            output,
            start,
            wait.max_bytes,
            Mode::Text,
            reason,
            Some(size),
        )
        .0
    }

    #[tool(
        description = "Detach a session, cancel waiting actions, and wait for any write already in flight. Does not stop the bridge or the device program."
    )]
    async fn serial_detach(&self, Parameters(args): Parameters<SessionId>) -> CallToolResult {
        if let Some(session) = self.hub.session(&args.session_id) {
            session.access.close().await;
            self.hub.sessions.lock().unwrap().remove(&args.session_id);
        }
        CallToolResult::structured(json!({ "detached": true }))
    }
}

struct Wait {
    pattern: Option<Regex>,
    timeout: Duration,
    max_bytes: usize,
}

impl Wait {
    fn new(
        pattern: Option<&str>,
        timeout_ms: u64,
        max_bytes: Option<usize>,
    ) -> Result<Self, String> {
        let max_bytes = max_bytes.unwrap_or(16_384);
        if timeout_ms > 120_000 || !(4..=MAX_BYTES).contains(&max_bytes) {
            return Err("timeout_ms must be 0–120000 and max_bytes must be 4–65536".into());
        }
        let pattern = pattern
            .map(|source| {
                if source.len() > 4096 {
                    return Err("regex is too long".into());
                }
                regex::RegexBuilder::new(source)
                    .size_limit(256 * 1024)
                    .build()
                    .map_err(|error| error.to_string())
            })
            .transpose()?;
        Ok(Self {
            pattern,
            timeout: Duration::from_millis(timeout_ms),
            max_bytes,
        })
    }

    async fn collect(
        &self,
        session: &Session,
        offset: u64,
        mut updates: watch::Receiver<()>,
        idle: Option<Duration>,
    ) -> (Output, &'static str) {
        let deadline = Instant::now() + self.timeout;
        let mut idle_at = None;
        let mut observed = offset;
        loop {
            updates.borrow_and_update();
            let output = session.bridge.output_since(offset);
            if session.access.cancellation().is_cancelled() {
                return (output, "cancelled");
            }
            if session.bridge.cancellation().is_cancelled() {
                return (output, "disconnected");
            }
            let now = Instant::now();
            if let Some(pattern) = &self.pattern {
                if !output.bytes.is_empty()
                    && pattern.is_match(&session.encoding.decode(&output.bytes))
                {
                    return (output, "matched");
                }
            } else if let Some(idle) = idle {
                if output.end > observed {
                    observed = output.end;
                    idle_at = Some(now + idle);
                }
                if idle_at.is_some_and(|due| now >= due) {
                    return (output, "idle");
                }
            } else if !output.bytes.is_empty() || self.timeout.is_zero() {
                return (output, "available");
            }
            if now >= deadline {
                return (output, "timeout");
            }
            tokio::select! {
                () = session.access.cancellation().cancelled() => (),
                () = session.bridge.cancellation().cancelled() => (),
                _ = updates.changed() => (),
                () = time::sleep_until(idle_at.unwrap_or(deadline).min(deadline)) => (),
            }
        }
    }
}

fn encode(
    session: &Session,
    text: &str,
    mode: Mode,
    newline: Newline,
) -> Result<Vec<u8>, &'static str> {
    let mut data = match mode {
        Mode::Text => session.encoding.encode(text)?,
        Mode::Hex => {
            if !newline.bytes().is_empty() {
                return Err("hex data does not support a newline");
            }
            let digits: Vec<_> = text
                .bytes()
                .filter(|byte| !byte.is_ascii_whitespace())
                .collect();
            let (pairs, remainder) = digits.as_chunks::<2>();
            if !remainder.is_empty() {
                return Err("hex data must contain pairs of digits");
            }
            pairs
                .iter()
                .map(|&[high, low]| {
                    let high = char::from(high).to_digit(16).ok_or("invalid hex digit")?;
                    let low = char::from(low).to_digit(16).ok_or("invalid hex digit")?;
                    Ok((high * 16 + low) as u8)
                })
                .collect::<Result<_, &str>>()?
        }
    };
    data.extend_from_slice(newline.bytes());
    if data.is_empty() || data.len() > MAX_BYTES {
        return Err("write must contain 1–65536 bytes");
    }
    Ok(data)
}

fn output_result(
    session: &Session,
    output: Output,
    offset: u64,
    limit: usize,
    mode: Mode,
    reason: &str,
    written: Option<usize>,
) -> (CallToolResult, u64) {
    let mut page = &output.bytes[..output.bytes.len().min(limit)];
    if matches!((mode, session.encoding), (Mode::Text, Encoding::Utf8))
        && matches!(reason, "available" | "matched" | "idle" | "timeout")
    {
        // Skip known invalid subsequences, but retain an unfinished final character for the next page.
        let mut remaining = page;
        while let Err(error) = std::str::from_utf8(remaining) {
            let valid = error.valid_up_to();
            let Some(invalid) = error.error_len() else {
                page = &page[..page.len() - remaining.len() + valid];
                break;
            };
            remaining = &remaining[valid + invalid..];
        }
    }
    let text = match mode {
        Mode::Text => session.encoding.decode(page),
        Mode::Hex => {
            let mut hex = String::with_capacity(page.len() * 2);
            for byte in page {
                write!(&mut hex, "{byte:02x}").expect("writing to a String succeeds");
            }
            hex
        }
    };
    let next = output.start + page.len() as u64;
    let mut response = json!({ "output": text, "start_cursor": output.start, "next_cursor": next,
        "observed_end_cursor": output.end, "dropped_bytes": output.start.saturating_sub(offset),
        "truncated": output.bytes.len() > limit, "pending": next < output.end, "completion_reason": reason });
    if let Some(size) = written {
        response["bytes_written"] = json!(size);
        response["exit_code"] = Value::Null;
    }
    (CallToolResult::structured(response), next)
}

fn failure(reason: &str, error: impl std::fmt::Display) -> CallToolResult {
    CallToolResult::structured_error(
        json!({ "completion_reason": reason, "error": error.to_string() }),
    )
}

fn invalid_session() -> CallToolResult {
    failure(
        "invalid_session",
        "session is no longer attached; attach to the running bridge again",
    )
}

fn busy() -> CallToolResult {
    failure("busy", "another send or execute is active on this bridge")
}

fn write_failure(error: io::Error) -> CallToolResult {
    match error.kind() {
        io::ErrorKind::WouldBlock => failure("busy", error),
        io::ErrorKind::Interrupted => failure("cancelled", "write cancelled before starting"),
        io::ErrorKind::NotConnected => failure("disconnected", error),
        _ => failure(
            "write_error",
            format!("{error}; write may be partial, do not retry automatically"),
        ),
    }
}
