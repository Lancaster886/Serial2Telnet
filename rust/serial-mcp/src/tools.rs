use std::{
    collections::HashMap,
    fmt::Write as _,
    io,
    sync::{Arc, Mutex},
    time::Duration,
};

use bridge_core::{
    BridgeConnection, BridgeState, DataBits, FlowControl, Output, Parity, SerialAccess, StopBits,
};
use rmcp::{
    ServerHandler,
    handler::server::{router::tool::ToolRouter, wrapper::Parameters},
    model::{CallToolResult, ServerCapabilities, ServerConfig},
    schemars::{self, JsonSchema},
    tool, tool_router,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tokio::{
    sync::{Mutex as AsyncMutex, watch},
    time::{self, Instant},
};
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use super::Bridges;
mod transfer;
use transfer::TransferArgs;

const MAX_SESSIONS: usize = 128;
const MAX_BYTES: usize = 65_536;

pub(super) struct Hub {
    bridges: Bridges,
    cancel: CancellationToken,
    sessions: Mutex<HashMap<String, Arc<Session>>>,
    dav: super::dav::Store,
}

struct Session {
    bridge: BridgeConnection,
    access: SerialAccess,
    cursor: AsyncMutex<u64>,
    encoding: Encoding,
    newline: Newline,
    command: Mutex<Option<CommandRecord>>,
}

#[derive(Clone)]
struct CommandRecord {
    id: String,
    start: u64,
    completion: Arc<std::sync::OnceLock<(u8, u64)>>,
}

impl CommandRecord {
    fn new(id: String, start: u64) -> Self {
        Self {
            id,
            start,
            completion: Default::default(),
        }
    }
    fn marker(&self, text: &str) -> Option<(u8, usize)> {
        let prefix = format!("\n__MCP_{}:", self.id);
        let start = text.find(&prefix)? + prefix.len();
        let end = start + text[start..].find('\n')?;
        Some((
            text[start..end].trim_end_matches('\r').parse().ok()?,
            end + 1,
        ))
    }
}

impl Hub {
    pub(super) fn new(bridges: Bridges, cancel: CancellationToken, dav: super::dav::Store) -> Self {
        Self {
            bridges,
            cancel,
            sessions: Mutex::default(),
            dav,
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
    async fn call_tool(
        &self,
        request: rmcp::model::CallToolRequestParams,
        context: rmcp::service::RequestContext<rmcp::RoleServer>,
    ) -> Result<rmcp::model::CallToolResponse, rmcp::ErrorData> {
        let cancel = context.ct.clone();
        let session = request
            .arguments
            .as_ref()
            .and_then(|a| a.get("session_id"))
            .and_then(Value::as_str)
            .and_then(|id| self.hub.session(id));
        let call = rmcp::handler::server::tool::ToolCallContext::new(self, request, context);
        // Dropping the handler cancels any queued serial receipt. A driver write
        // that has already begun must settle before we acknowledge cancellation.
        tokio::select! {biased;
            ()=cancel.cancelled()=>(),
            result=self.tool_router.call(call)=>return result,
        }
        if let Some(s) = session {
            s.access.wait_for_write().await;
        }
        Ok(CallToolResult::structured(json!({"completion_reason":"cancelled"})).into())
    }

    fn get_info(&self) -> ServerConfig {
        ServerConfig::new(ServerCapabilities::builder().enable_tools().build())
            .with_instructions("Ask the user which serial port to operate. Attach only to its running bridge. Read between writes, never retry an uncertain write, and detach before handing control back to the user. Detach does not stop programs on the device.")
    }
}

#[derive(Clone, Copy, Default, Deserialize, Serialize, JsonSchema)]
#[serde(rename_all = "lowercase")]
enum Encoding {
    #[default]
    #[serde(rename = "utf-8")]
    Utf8,
    Ascii,
    #[serde(rename = "latin-1")]
    Latin1,
    Gbk,
    Gb18030,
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
            Self::Gbk | Self::Gb18030 => self
                .chinese()
                .decode_without_bom_handling(data)
                .0
                .into_owned(),
        }
    }

    fn encode(self, text: &str) -> Result<Vec<u8>, &'static str> {
        match self {
            Self::Utf8 => Ok(text.as_bytes().to_vec()),
            Self::Gbk | Self::Gb18030 => {
                let (data, _, errors) = self.chinese().encode(text);
                if errors {
                    Err("text cannot be represented in selected encoding")
                } else {
                    Ok(data.into_owned())
                }
            }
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

    fn chinese(self) -> &'static encoding_rs::Encoding {
        if matches!(self, Self::Gbk) {
            encoding_rs::GBK
        } else {
            encoding_rs::GB18030
        }
    }
}

#[derive(Clone, Copy, Default, Deserialize, Serialize, JsonSchema)]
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

#[derive(Clone, Copy, Default, Deserialize, Serialize, JsonSchema)]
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
    #[serde(default)]
    clean: bool,
    command_id: Option<String>,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct SendArgs {
    session_id: String,
    data: String,
    #[serde(default)]
    mode: Mode,
    newline: Option<Newline>,
    wait_for: Option<String>,
    trigger_command: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Default, Deserialize, JsonSchema)]
#[serde(rename_all = "lowercase")]
enum ExecutionMode {
    #[default]
    Raw,
    Posix,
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
    #[serde(default)]
    execution_mode: ExecutionMode,
    #[serde(default)]
    clean: bool,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
struct SessionId {
    session_id: String,
}

#[tool_router]
impl SerialTools {
    #[tool(
        description = "Probe file transfer capabilities on an explicitly attached, confirmed POSIX shell."
    )]
    async fn file_probe(&self, Parameters(args): Parameters<SessionId>) -> CallToolResult {
        let Some(session) = self.hub.session(&args.session_id) else {
            return invalid_session();
        };
        transfer::probe(&session, &self.hub.dav).await
    }

    #[tool(
        description = "Transfer and verify a file between the MCP server host and an attached POSIX board. Never executes the resulting file. Requires explicit host and board paths."
    )]
    async fn file_transfer(&self, Parameters(args): Parameters<TransferArgs>) -> CallToolResult {
        let Some(session) = self.hub.session(&args.session_id) else {
            return invalid_session();
        };
        transfer::run(&session, &self.hub.dav, args).await
    }

    #[tool(
        description = "Clean up only journaled WebDAV objects. After an uncertain board upload, confirm it has stopped before calling."
    )]
    async fn file_cleanup(&self) -> CallToolResult {
        match self.hub.dav.cleanup(true).await {
            Ok(value) => CallToolResult::structured(value),
            Err(e) => failure("cleanup_error", e),
        }
    }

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
            .map(|bridge| bridge_snapshot(bridge, &bridge.status()))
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
                let matches = if cfg!(windows)
                    || device
                        .get(..3)
                        .is_some_and(|p| p.eq_ignore_ascii_case("COM"))
                        && device.len() > 3
                        && device.as_bytes()[3..].iter().all(u8::is_ascii_digit)
                {
                    device.eq_ignore_ascii_case(&args.port)
                } else {
                    device == &args.port
                };
                matches && matches!(bridge.status().state, BridgeState::Running(_))
            })
            .cloned();
        let Some(bridge) = bridge else {
            return failure("disconnected", "start this serial bridge first");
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
        let id = Uuid::new_v4().simple().to_string();
        let status = bridge.status();
        let cursor = status.rx_bytes;
        let mut snapshot = bridge_snapshot(&bridge, &status);
        snapshot["session_id"] = json!(id);
        snapshot["encoding"] = json!(args.encoding);
        snapshot["newline"] = json!(args.newline);
        snapshot["cursor"] = json!(cursor);
        sessions.insert(
            id.clone(),
            Arc::new(Session {
                bridge,
                cursor: AsyncMutex::new(cursor),
                access: SerialAccess::new(&self.hub.cancel),
                encoding: args.encoding,
                newline: args.newline,
                command: Mutex::default(),
            }),
        );
        CallToolResult::structured(snapshot)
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
        let command = if let Some(id) = args.command_id {
            let tracked = session.command.lock().unwrap().clone();
            match tracked.filter(|c| c.id == id && args.tail_lines.is_none()) {
                Some(command) => Some(command),
                None => {
                    return failure(
                        "invalid_argument",
                        "unknown command_id or incompatible tail_lines",
                    );
                }
            }
        } else {
            None
        };
        let Ok(mut cursor) = session.cursor.try_lock() else {
            return busy();
        };
        let offset = if let Some(lines) = args.tail_lines {
            if !(1..=10_000).contains(&lines) || args.cursor.is_some() || wait.pattern.is_some() {
                return failure(
                    "invalid_argument",
                    "tail_lines must be 1–10000 and cannot be combined with cursor or wait_for",
                );
            }
            let output = session.bridge.output_since(0);
            let bytes = &output.bytes;
            let skip = (0..bytes.len().saturating_sub(1))
                .rev()
                .filter(|&i| bytes[i] == b'\n' || (bytes[i] == b'\r' && bytes[i + 1] != b'\n'))
                .nth(lines - 1)
                .map_or(0, |i| i + 1);
            output.start + skip as u64
        } else {
            args.cursor.unwrap_or(*cursor)
        };
        if offset > session.bridge.status().rx_bytes {
            return failure("invalid_argument", "cursor is beyond the RX stream");
        }
        let (output, reason, matched) = wait
            .collect(
                &session,
                offset,
                session.bridge.rx_updates(),
                None,
                command.as_ref(),
            )
            .await;
        let (mut result, next) = output_result(
            &session,
            output,
            offset,
            wait.max_bytes,
            args.mode,
            reason,
            None,
            args.clean,
        );
        result["matched"] = json!(matched);
        if let Some(command) = command {
            record_result(&mut result, &session, &command, reason);
        }
        if args.tail_lines.is_none() {
            *cursor = next;
        }
        CallToolResult::structured(result)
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
        if args.trigger_command.is_some() && args.wait_for.is_none() {
            return failure("invalid_argument", "trigger_command requires wait_for");
        }
        let wait = match Wait::new(
            args.wait_for.as_deref(),
            args.timeout_ms.unwrap_or(10_000),
            None,
        ) {
            Ok(wait) => wait,
            Err(e) => return failure("invalid_argument", e),
        };
        let Some(operation) = session.bridge.try_operation() else {
            return busy();
        };
        let mut trigger_size = 0;
        let Ok(mut cursor) = session.cursor.try_lock() else {
            return busy();
        };
        let mut observation = Value::Null;
        if wait.pattern.is_some() {
            let updates = session.bridge.rx_updates();
            let start = session.bridge.status().rx_bytes;
            if let Some(trigger) = args.trigger_command {
                let data = match encode(&session, &trigger, Mode::Text, session.newline) {
                    Ok(data) => data,
                    Err(e) => return failure("invalid_argument", e),
                };
                trigger_size = match operation.write(data, &session.access).await {
                    Ok(n) => n,
                    Err(e) => {
                        return extend_result(
                            write_failure(e),
                            json!({"phase":"trigger","next_cursor":start}),
                        );
                    }
                };
            }
            let (output, reason, matched) =
                wait.collect(&session, start, updates, None, None).await;
            let (result, next) = output_result(
                &session,
                output,
                start,
                wait.max_bytes,
                Mode::Text,
                reason,
                None,
                false,
            );
            *cursor = next;
            observation = result;
            observation["matched"] = json!(matched);
            if reason != "matched" {
                observation["bytes_written"] = json!(0);
                observation["trigger_bytes_written"] = json!(trigger_size);
                return CallToolResult::structured(observation);
            }
        }
        let result = match operation.write(data, &session.access).await {
            Ok(size) => CallToolResult::structured(
                json!({ "completion_reason": "sent", "bytes_written": size, "trigger_bytes_written":trigger_size }),
            ),
            Err(error) => write_failure(error),
        };
        extend_result(
            result,
            json!({"observation":observation,"trigger_bytes_written":trigger_size}),
        )
    }

    #[tool(
        description = "Send once, then collect output. Raw mode waits for regex or idle; posix mode tracks an exit code in a confirmed POSIX shell. Never retries."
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
        let id = Uuid::new_v4().simple().to_string();
        let posix = matches!(args.execution_mode, ExecutionMode::Posix);
        let line = if posix {
            if args.command.contains(['\r', '\n', '\0'])
                || matches!(args.newline.unwrap_or(session.newline), Newline::None)
            {
                return failure(
                    "invalid_argument",
                    "posix requires one shell line and a command newline",
                );
            }
            format!(
                "( eval '{}' ); printf '\\n%s%s:%d\\n' '__MCP_' '{}' \"$?\"",
                args.command.replace('\'', "'\\''"),
                id
            )
        } else {
            args.command
        };
        let data = match encode(
            &session,
            &line,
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
        let Ok(mut cursor) = session.cursor.try_lock() else {
            return busy();
        };
        let command = posix.then(|| CommandRecord::new(id, start));
        if let Some(command) = &command {
            *session.command.lock().unwrap() = Some(command.clone());
        }
        let size = match operation.write(data, &session.access).await {
            Ok(size) => size,
            Err(error) => {
                return extend_result(
                    write_failure(error),
                    json!({"next_cursor":start,"command_id":command.as_ref().map(|c|&c.id)}),
                );
            }
        };
        let (output, reason, matched) = wait
            .collect(
                &session,
                start,
                updates,
                Some(Duration::from_millis(idle_ms)),
                command.as_ref(),
            )
            .await;
        let (mut result, next) = output_result(
            &session,
            output,
            start,
            wait.max_bytes,
            Mode::Text,
            reason,
            Some(size),
            args.clean,
        );
        *cursor = next;
        result["matched"] = json!(matched);
        if let Some(command) = command {
            record_result(&mut result, &session, &command, reason);
        }
        CallToolResult::structured(result)
    }

    #[tool(
        description = "Detach a session, cancel waiting actions, and wait for any write already in flight. Does not stop the bridge or the device program."
    )]
    async fn serial_detach(&self, Parameters(args): Parameters<SessionId>) -> CallToolResult {
        if let Some(session) = self.hub.session(&args.session_id) {
            session.access.close().await;
            self.hub.sessions.lock().unwrap().remove(&args.session_id);
        }
        CallToolResult::structured(
            json!({ "session_id":args.session_id,"detached": true,"bridge_stopped":false }),
        )
    }
}

fn bridge_snapshot(bridge: &BridgeConnection, status: &bridge_core::BridgeStatus) -> Value {
    let c = bridge.config();
    let (state, address, error) = match &status.state {
        BridgeState::Starting => ("starting", c.listen, None),
        BridgeState::Running(a) => ("running", *a, None),
        BridgeState::Stopping => ("stopping", c.listen, None),
        BridgeState::Stopped => ("stopped", c.listen, None),
        BridgeState::Failed(e) => ("failed", c.listen, Some(e)),
    };
    let bits = match c.data_bits {
        DataBits::Five => 5,
        DataBits::Six => 6,
        DataBits::Seven => 7,
        DataBits::Eight => 8,
    };
    let stop = match c.stop_bits {
        StopBits::One => 1.0,
        StopBits::OnePointFive => 1.5,
        StopBits::Two => 2.0,
    };
    let parity = match c.parity {
        Parity::None => "N",
        Parity::Odd => "O",
        Parity::Even => "E",
        Parity::Mark => "M",
        Parity::Space => "S",
    };
    let flow = match c.flow_control {
        FlowControl::None => "none",
        FlowControl::Hardware => "rtscts",
        FlowControl::Software => "xonxoff",
        FlowControl::DsrDtr => "dsrdtr",
    };
    json!({"port":c.device,"baudrate":c.baud_rate,"state":state,"telnet_host":address.ip(),"telnet_port":address.port(),"error":error,
        "rx_bytes":status.rx_bytes,"tx_bytes":status.tx_bytes,"telnet_endpoint":address.to_string(),"oldest_cursor":status.oldest_cursor,"next_cursor":status.rx_bytes,"last_rx_at":status.last_rx_at,
        "serial":{"port":c.device,"baudrate":c.baud_rate,"bytesize":bits,"stopbits":stop,"parity":parity,"flow_control":flow}})
}

fn extend_result(result: CallToolResult, fields: Value) -> CallToolResult {
    let failed = result.is_error == Some(true);
    let mut value = result.structured_content.unwrap();
    value
        .as_object_mut()
        .unwrap()
        .extend(fields.as_object().unwrap().clone());
    if failed {
        CallToolResult::structured_error(value)
    } else {
        CallToolResult::structured(value)
    }
}

struct Wait {
    pattern: Option<fancy_regex::Regex>,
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
                if source.is_empty() || source.chars().count() > 4096 {
                    return Err("regex must contain 1..4096 characters".into());
                }
                fancy_regex::RegexBuilder::new(source)
                    .backtrack_limit(100_000)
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
        command: Option<&CommandRecord>,
    ) -> (Output, &'static str, Option<String>) {
        let deadline = Instant::now() + self.timeout;
        let mut idle_at = None;
        let mut observed = offset;
        loop {
            updates.borrow_and_update();
            let output = session.bridge.output_since(offset);
            if session.access.cancellation().is_cancelled() {
                return (output, "cancelled", None);
            }
            if session.bridge.cancellation().is_cancelled() {
                return (output, "disconnected", None);
            }
            let now = Instant::now();
            if let Some(command) = command {
                let history = session.bridge.output_since(command.start);
                if command.completion.get().is_none() {
                    // The marker is ASCII in every session encoding. Preserve its absolute
                    // byte cursor so a later read still knows the exit code after RX wraps.
                    let prefix = format!("\n__MCP_{}:", command.id);
                    if let Some(i) = history
                        .bytes
                        .windows(prefix.len())
                        .position(|w| w == prefix.as_bytes())
                    {
                        let tail = &history.bytes[i + prefix.len()..];
                        if let Some(n) = tail.iter().position(|b| *b == b'\n')
                            && let Ok(digits) = std::str::from_utf8(&tail[..n])
                            && let Ok(code) = digits.trim_end_matches('\r').parse::<u8>()
                        {
                            let _ = command
                                .completion
                                .set((code, history.start + (i + prefix.len() + n + 1) as u64));
                        }
                    }
                }
                if let Some(&(_, end)) = command.completion.get() {
                    let after = end.saturating_sub(history.start) as usize;
                    match &self.pattern {
                        None => return (output, "shell_exit", None),
                        Some(p) => {
                            if let Some(bytes) = history.bytes.get(after..) {
                                match p.find(&session.encoding.decode(bytes)) {
                                    Ok(Some(m)) => {
                                        return (output, "matched", Some(m.as_str().to_owned()));
                                    }
                                    Err(_) => return (output, "pattern_timeout", None),
                                    Ok(None) => (),
                                }
                            }
                        }
                    }
                }
            } else if let Some(pattern) = &self.pattern {
                match pattern.find(&session.encoding.decode(&output.bytes)) {
                    Ok(Some(m)) => return (output, "matched", Some(m.as_str().to_owned())),
                    Err(_) => return (output, "pattern_timeout", None),
                    Ok(None) => (),
                }
            } else if let Some(idle) = idle {
                if output.end > observed {
                    observed = output.end;
                    idle_at = Some(now + idle);
                }
                if idle_at.is_some_and(|due| now >= due) {
                    return (output, "idle", None);
                }
            } else if !output.bytes.is_empty() || self.timeout.is_zero() {
                return (output, "available", None);
            }
            if now >= deadline {
                return (output, "timeout", None);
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

#[allow(clippy::too_many_arguments)]
fn output_result(
    session: &Session,
    output: Output,
    offset: u64,
    limit: usize,
    mode: Mode,
    reason: &str,
    written: Option<usize>,
    clean: bool,
) -> (Value, u64) {
    let mut page = &output.bytes[..output.bytes.len().min(limit)];
    if matches!((mode, session.encoding), (Mode::Text, Encoding::Utf8))
        && (reason != "disconnected" || page.len() < output.bytes.len())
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
    if matches!(mode, Mode::Text)
        && matches!(session.encoding, Encoding::Gbk | Encoding::Gb18030)
        && (reason != "disconnected" || page.len() < output.bytes.len())
    {
        page = &page[..complete_gb_prefix(page)];
    }
    let text = match mode {
        Mode::Text => session.encoding.decode(page),
        Mode::Hex => {
            let mut hex = String::with_capacity(page.len() * 2);
            for byte in page {
                if !hex.is_empty() {
                    hex.push(' ');
                }
                write!(&mut hex, "{byte:02x}").expect("writing to a String succeeds");
            }
            hex
        }
    };
    let next = output.start + page.len() as u64;
    let mut response = json!({ "output": text, "start_cursor": output.start, "next_cursor": next,
        "observed_end_cursor": output.end, "dropped_bytes": output.start.saturating_sub(offset),
        "truncated": output.bytes.len() > limit, "pending": next < output.end, "completion_reason": reason,
        "last_rx_at":output.last_rx_at,"matched":null,"mode":mode,"timed_out":reason=="timeout","disconnected":session.bridge.cancellation().is_cancelled(),"exit_code":null });
    if let Some(size) = written {
        response["bytes_written"] = json!(size);
        response["exit_code"] = Value::Null;
    }
    if clean && matches!(mode, Mode::Text) {
        let history = session.bridge.output_since(0);
        let before = output.start.saturating_sub(history.start) as usize;
        let prefix = session
            .encoding
            .decode(&history.bytes[..before.min(history.bytes.len())]);
        response["clean_output"] = json!(clean_page(&prefix, &session.encoding.decode(page)));
    }
    (response, next)
}

// GBK and GB18030 decoders use the same lead/trail state machine. A four-byte
// scalar can span two history pages; never advance the cursor into that scalar.
fn complete_gb_prefix(bytes: &[u8]) -> usize {
    let mut i = 0;
    while i < bytes.len() {
        if !(0x81..=0xfe).contains(&bytes[i]) {
            i += 1;
            continue;
        }
        let Some(&b) = bytes.get(i + 1) else { break };
        if b.is_ascii_digit() {
            let Some(c) = bytes.get(i + 2) else { break };
            if (0x81..=0xfe).contains(c) {
                let Some(d) = bytes.get(i + 3) else { break };
                if d.is_ascii_digit() {
                    i += 4;
                    continue;
                }
            }
        } else if (0x40..=0xfe).contains(&b) && b != 0x7f {
            i += 2;
            continue;
        }
        i += 1;
    }
    i
}

fn record_result(value: &mut Value, session: &Session, command: &CommandRecord, reason: &str) {
    let history = session.bridge.output_since(command.start);
    let code = command.completion.get().map(|(code, _)| *code).or_else(|| {
        command
            .marker(&session.encoding.decode(&history.bytes))
            .map(|(code, _)| code)
    });
    value["command_id"] = json!(command.id);
    value["command_start_cursor"] = json!(command.start);
    value["exit_code"] = json!(code);
    value["command_completed"] = json!(code.is_some());
    value["prompt_matched"] = json!(reason == "matched");
}

fn clean_page(prefix: &str, text: &str) -> String {
    enum State {
        Text,
        Escape,
        Csi,
        Osc,
        OscEscape,
    }
    let mut state = State::Text;
    let mut cr = false;
    let mut out = String::new();
    for (emit, part) in [(false, prefix), (true, text)] {
        for ch in part.chars() {
            state = match state {
                State::Text if ch == '\x1b' => State::Escape,
                State::Text => {
                    if matches!(ch, '\r' | '\n') {
                        if emit && !cr {
                            out.push('\n');
                        }
                        cr = ch == '\r';
                    } else if ch == '\t' || (ch >= ' ' && ch != '\x7f') {
                        if emit {
                            out.push(ch);
                        }
                        cr = false;
                    }
                    State::Text
                }
                State::Escape if ch == '[' => State::Csi,
                State::Escape if ch == ']' => State::Osc,
                State::Csi if !('@'..='~').contains(&ch) => State::Csi,
                State::Osc | State::OscEscape if ch == '\x1b' => State::OscEscape,
                State::OscEscape if ch == '\\' => State::Text,
                State::Osc | State::OscEscape if ch != '\x07' => State::Osc,
                _ => State::Text,
            };
        }
    }
    out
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
    if let Some(partial) = error
        .get_ref()
        .and_then(|e| e.downcast_ref::<bridge_core::PartialWrite>())
    {
        return CallToolResult::structured(
            json!({"completion_reason":"partial_write","bytes_written":partial.0}),
        );
    }
    let result = match error.kind() {
        io::ErrorKind::WouldBlock => failure("busy", error),
        io::ErrorKind::Interrupted => {
            CallToolResult::structured(json!({"completion_reason":"cancelled"}))
        }
        io::ErrorKind::NotConnected => {
            CallToolResult::structured(json!({"completion_reason":"disconnected"}))
        }
        _ => {
            return CallToolResult::structured(
                json!({"completion_reason":"write_error","error":error.to_string(),"bytes_written":null,"write_outcome_uncertain":true}),
            );
        }
    };
    extend_result(result, json!({"bytes_written":0}))
}
