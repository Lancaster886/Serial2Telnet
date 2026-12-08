//! In-process serial-to-Telnet bridges. Each handle owns one running bridge.

mod line_settings;
mod telnet;

use std::{
    collections::VecDeque,
    io,
    net::SocketAddrV4,
    sync::{Arc, Mutex},
    time::Duration,
};

use bytes::Bytes;
use serde::{Deserialize, Serialize};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt},
    net::TcpListener,
    runtime::Handle,
    sync::{Mutex as AsyncMutex, OwnedMutexGuard, broadcast, mpsc, oneshot, watch},
    task::{JoinError, JoinHandle},
    time::timeout,
};
use tokio_util::sync::CancellationToken;

pub use line_settings::{FlowControl, Parity, StopBits};
pub use serialport::{DataBits, SerialPortInfo, available_ports};

const OUTPUT_HISTORY_BYTES: usize = 1024 * 1024;
const QUEUE_CHUNKS: usize = 128;
const CHUNK_SIZE: usize = 4096;
const WRITE_TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Clone, Debug, Eq, PartialEq, Deserialize, Serialize)]
pub struct BridgeConfig {
    pub device: String,
    pub baud_rate: u32,
    pub data_bits: DataBits,
    pub stop_bits: StopBits,
    pub parity: Parity,
    pub flow_control: FlowControl,
    pub listen: SocketAddrV4,
}

impl BridgeConfig {
    pub fn new(device: String, listen: SocketAddrV4) -> Self {
        Self {
            device,
            baud_rate: 115_200,
            data_bits: DataBits::Eight,
            stop_bits: StopBits::One,
            parity: Parity::None,
            flow_control: FlowControl::None,
            listen,
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum BridgeState {
    Starting,
    Running(SocketAddrV4),
    Stopping,
    Stopped,
    Failed(String),
}

#[derive(Clone, Debug)]
pub struct BridgeStatus {
    pub state: BridgeState,
    pub clients: usize,
    pub rx_bytes: u64,
    pub tx_bytes: u64,
    pub oldest_cursor: u64,
    pub last_rx_at: Option<f64>,
}

/// A slice of the retained serial output, with byte offsets relative to this run.
pub struct Output {
    /// Offset of the first byte returned. It can jump if the reader fell behind.
    pub start: u64,
    pub end: u64,
    pub bytes: Vec<u8>,
    pub last_rx_at: Option<f64>,
}

struct Shared {
    status: BridgeStatus,
    output: VecDeque<u8>,
}

/// Owns a serial device and all Telnet connections until stopped or dropped.
pub struct Bridge {
    connection: BridgeConnection,
    task: Option<JoinHandle<()>>,
}

/// Access to one bridge generation. This handle does not own the serial port.
#[derive(Clone)]
pub struct BridgeConnection {
    config: Arc<BridgeConfig>,
    shared: Arc<Mutex<Shared>>,
    cancel: CancellationToken,
    input: mpsc::Sender<SerialWrite>,
    rx_updates: watch::Sender<()>,
    operation: Arc<AsyncMutex<()>>,
}

/// A caller's write lifetime. Closing it cancels queued writes and waits for a write in flight.
pub struct SerialAccess {
    cancel: CancellationToken,
    writing: Arc<AsyncMutex<()>>,
}

impl SerialAccess {
    pub fn new(parent: &CancellationToken) -> Self {
        Self {
            cancel: parent.child_token(),
            writing: Arc::new(AsyncMutex::new(())),
        }
    }

    pub fn cancellation(&self) -> &CancellationToken {
        &self.cancel
    }

    pub async fn close(&self) {
        self.cancel.cancel();
        self.wait_for_write().await;
    }

    pub async fn wait_for_write(&self) {
        let _writing = self.writing.lock().await;
    }
}

pub(crate) struct SerialWrite {
    bytes: Vec<u8>,
    receipt: Option<WriteReceipt>,
}

struct WriteReceipt {
    cancel: CancellationToken,
    writing: Arc<AsyncMutex<()>>,
    reply: oneshot::Sender<io::Result<usize>>,
    _operation: Arc<OwnedMutexGuard<()>>,
}

/// One exclusive command on a bridge; a queued write retains it until serviced.
pub struct SerialOperation<'a> {
    connection: &'a BridgeConnection,
    guard: Arc<OwnedMutexGuard<()>>,
}

impl From<Vec<u8>> for SerialWrite {
    fn from(bytes: Vec<u8>) -> Self {
        Self {
            bytes,
            receipt: None,
        }
    }
}

impl Bridge {
    /// Schedule startup off the caller's thread. Observe `status` for the result.
    pub fn start(config: BridgeConfig, runtime: &Handle) -> Self {
        let shared = Arc::new(Mutex::new(Shared {
            status: BridgeStatus {
                state: BridgeState::Starting,
                clients: 0,
                rx_bytes: 0,
                tx_bytes: 0,
                oldest_cursor: 0,
                last_rx_at: None,
            },
            output: VecDeque::new(),
        }));
        let (input, incoming) = mpsc::channel(QUEUE_CHUNKS);
        let connection = BridgeConnection {
            config: Arc::new(config),
            shared,
            cancel: CancellationToken::new(),
            input,
            rx_updates: watch::channel(()).0,
            operation: Arc::new(AsyncMutex::new(())),
        };
        let task = runtime.spawn(run(connection.clone(), incoming));
        Self {
            connection,
            task: Some(task),
        }
    }

    pub fn connection(&self) -> BridgeConnection {
        self.connection.clone()
    }

    pub fn status(&self) -> BridgeStatus {
        self.connection.status()
    }

    pub fn output_since(&self, offset: u64) -> Output {
        self.connection.output_since(offset)
    }

    /// Queue interactive input on this running bridge, in the same FIFO as Telnet input.
    pub fn queue_input(&self, bytes: Vec<u8>) -> io::Result<()> {
        if !matches!(self.status().state, BridgeState::Running(_)) {
            return Err(io::ErrorKind::NotConnected.into());
        }
        self.connection
            .input
            .try_send(bytes.into())
            .map_err(|error| match error {
                mpsc::error::TrySendError::Full(_) => io::ErrorKind::WouldBlock.into(),
                mpsc::error::TrySendError::Closed(_) => io::ErrorKind::NotConnected.into(),
            })
    }

    pub fn request_stop(&self) {
        let mut shared = self.connection.shared.lock().unwrap();
        self.connection.cancel.cancel();
        if matches!(
            shared.status.state,
            BridgeState::Starting | BridgeState::Running(_)
        ) {
            shared.status.state = BridgeState::Stopping;
        }
    }

    /// Stop and wait for the port, listener and clients to be released.
    pub async fn stop(&mut self) -> Result<(), JoinError> {
        self.request_stop();
        if let Some(task) = &mut self.task {
            let result = task.await;
            self.task = None;
            result?;
        }
        Ok(())
    }
}

impl Drop for Bridge {
    fn drop(&mut self) {
        self.connection.cancel.cancel();
    }
}

impl BridgeConnection {
    pub fn config(&self) -> &BridgeConfig {
        &self.config
    }

    pub fn status(&self) -> BridgeStatus {
        self.shared.lock().unwrap().status.clone()
    }

    pub fn cancellation(&self) -> &CancellationToken {
        &self.cancel
    }

    pub fn rx_updates(&self) -> watch::Receiver<()> {
        self.rx_updates.subscribe()
    }

    pub fn output_since(&self, offset: u64) -> Output {
        let shared = self.shared.lock().unwrap();
        let end = shared.status.rx_bytes;
        let oldest = end - shared.output.len() as u64;
        let start = offset.clamp(oldest, end);
        Output {
            start,
            end,
            last_rx_at: shared.status.last_rx_at,
            bytes: shared
                .output
                .range((start - oldest) as usize..)
                .copied()
                .collect(),
        }
    }

    /// Hold across a command and its response to reject overlapping MCP writes.
    pub fn try_operation(&self) -> Option<SerialOperation<'_>> {
        let guard = Arc::clone(&self.operation).try_lock_owned().ok()?;
        Some(SerialOperation {
            connection: self,
            guard: Arc::new(guard),
        })
    }
}

impl SerialOperation<'_> {
    /// Return bytes accepted by the host serial driver. An error can mean a partial write.
    pub async fn write(&self, bytes: Vec<u8>, access: &SerialAccess) -> io::Result<usize> {
        let bridge = self.connection;
        if bridge.cancel.is_cancelled() || !matches!(bridge.status().state, BridgeState::Running(_))
        {
            return Err(io::Error::new(
                io::ErrorKind::NotConnected,
                "bridge disconnected",
            ));
        }
        let cancel = access.cancel.child_token();
        if cancel.is_cancelled() {
            return Err(io::ErrorKind::Interrupted.into());
        }
        let _cancel_on_drop = cancel.clone().drop_guard();
        let (reply, result) = oneshot::channel();
        let receipt = WriteReceipt {
            cancel,
            writing: Arc::clone(&access.writing),
            reply,
            _operation: Arc::clone(&self.guard),
        };
        bridge
            .input
            .try_send(SerialWrite {
                bytes,
                receipt: Some(receipt),
            })
            .map_err(|error| match error {
                mpsc::error::TrySendError::Full(_) => {
                    io::Error::new(io::ErrorKind::WouldBlock, "serial write queue busy")
                }
                mpsc::error::TrySendError::Closed(_) => {
                    io::Error::new(io::ErrorKind::NotConnected, "bridge disconnected")
                }
            })?;
        result.await.map_err(|_| {
            io::Error::new(
                io::ErrorKind::BrokenPipe,
                "bridge disconnected during write",
            )
        })?
    }
}

async fn run(connection: BridgeConnection, input: mpsc::Receiver<SerialWrite>) {
    let _cancel_on_exit = connection.cancel.clone().drop_guard();
    let result = tokio::select! {
        biased;
        () = connection.cancel.cancelled() => Ok(()),
        result = serve(&connection, input) => result,
    };
    // The service future and all its I/O have been dropped before publishing the final state.
    let mut shared = connection.shared.lock().unwrap();
    shared.status.clients = 0;
    shared.status.state = match result {
        Err(error) if !connection.cancel.is_cancelled() => BridgeState::Failed(error.to_string()),
        _ => BridgeState::Stopped,
    };
}

async fn serve(
    connection: &BridgeConnection,
    input: mpsc::Receiver<SerialWrite>,
) -> io::Result<()> {
    let config = &connection.config;
    let shared = &connection.shared;
    if config.device.trim().is_empty() || config.baud_rate == 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Choose a serial device and a nonzero baud rate",
        ));
    }
    let listener = listen(config.listen)
        .map_err(|error| io::Error::other(format!("Telnet {}: {error}", config.listen)))?;
    let serial = line_settings::open(config)
        .map_err(|error| io::Error::other(format!("Serial {}: {error}", config.device)))?;
    let std::net::SocketAddr::V4(address) = listener.local_addr()? else {
        unreachable!("the listener was bound to an IPv4 address");
    };
    {
        let mut shared = shared.lock().unwrap();
        if shared.status.state != BridgeState::Starting {
            return Ok(());
        }
        shared.status.state = BridgeState::Running(address);
    }

    let (read, write) = tokio::io::split(serial);
    let (to_clients, _) = broadcast::channel(QUEUE_CHUNKS);
    tokio::select! {
        result = serial_read(read, &to_clients, connection) => result
            .map_err(|error| io::Error::other(format!("Serial {} read: {error}", config.device))),
        result = serial_write(write, input, shared) => result
            .map_err(|error| io::Error::other(format!("Serial {} write: {error}", config.device))),
        result = telnet::serve(listener, &to_clients, connection.input.clone(), |clients| {
            shared.lock().unwrap().status.clients = clients;
        }) => result.map_err(|error| io::Error::other(format!("Telnet {address}: {error}"))),
    }
}

fn listen(address: SocketAddrV4) -> io::Result<TcpListener> {
    #[cfg(unix)]
    let listener = {
        // Allow a stopped bridge to rebind while its previous clients are in TIME_WAIT.
        let socket = socket2::Socket::new(socket2::Domain::IPV4, socket2::Type::STREAM, None)?;
        socket.set_reuse_address(true)?;
        socket.bind(&std::net::SocketAddr::V4(address).into())?;
        socket.listen(128)?;
        std::net::TcpListener::from(socket)
    };
    #[cfg(not(unix))]
    let listener = std::net::TcpListener::bind(address)?;
    listener.set_nonblocking(true)?;
    TcpListener::from_std(listener)
}

async fn serial_read(
    mut serial: impl AsyncRead + Unpin,
    to_clients: &broadcast::Sender<Bytes>,
    connection: &BridgeConnection,
) -> io::Result<()> {
    let mut buffer = [0; CHUNK_SIZE];
    loop {
        let size = serial.read(&mut buffer).await?;
        if size == 0 {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "device disconnected",
            ));
        }
        let data = &buffer[..size];
        {
            let mut shared = connection.shared.lock().unwrap();
            let excess = (shared.output.len() + size).saturating_sub(OUTPUT_HISTORY_BYTES);
            shared.output.drain(..excess);
            shared.output.extend(data);
            shared.status.rx_bytes += size as u64;
            shared.status.oldest_cursor = shared.status.rx_bytes - shared.output.len() as u64;
            shared.status.last_rx_at = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .ok()
                .map(|t| t.as_secs_f64());
        }
        connection.rx_updates.send_replace(());
        if to_clients.receiver_count() != 0 {
            let _ = to_clients.send(telnet::escape(data));
        }
    }
}

async fn serial_write(
    mut serial: impl AsyncWrite + Unpin,
    mut input: mpsc::Receiver<SerialWrite>,
    shared: &Mutex<Shared>,
) -> io::Result<()> {
    while let Some(SerialWrite { bytes, receipt }) = input.recv().await {
        let acknowledged = if let Some(receipt) = receipt {
            let writing = receipt.writing.lock_owned().await;
            if receipt.cancel.is_cancelled() {
                let _ = receipt.reply.send(Err(io::ErrorKind::Interrupted.into()));
                continue;
            }
            Some((receipt.reply, writing, receipt._operation))
        } else {
            None
        };
        let mut written = 0;
        let result = timeout(WRITE_TIMEOUT, async {
            let mut remaining = bytes.as_slice();
            while !remaining.is_empty() {
                let size = serial.write(remaining).await?;
                if size == 0 && acknowledged.is_none() {
                    return Err(io::Error::from(io::ErrorKind::WriteZero));
                }
                shared.lock().unwrap().status.tx_bytes += size as u64;
                written += size;
                remaining = &remaining[size..];
                if acknowledged.is_some() {
                    break;
                }
            }
            Ok(())
        })
        .await
        .unwrap_or_else(|_| {
            Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "serial write timed out",
            ))
        });
        if let Some((reply, _writing, _operation)) = acknowledged {
            let _ = reply.send(match &result {
                Ok(()) if written != bytes.len() => Err(io::Error::other(PartialWrite(written))),
                Ok(()) => Ok(written),
                Err(error) => Err(io::Error::other(format!("serial driver: {error}"))),
            });
        }
        result?;
    }
    Ok(())
}

/// A completed driver write that accepted only this many bytes. Never resubmit it.
#[derive(Debug)]
pub struct PartialWrite(pub usize);
impl std::fmt::Display for PartialWrite {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "short serial write: {} bytes", self.0)
    }
}
impl std::error::Error for PartialWrite {}

#[cfg(test)]
mod write_tests {
    use super::*;

    #[tokio::test]
    async fn acknowledged_short_write_reports_prefix_without_resending() {
        let (device, mut observer) = tokio::io::duplex(2);
        let (sender, input) = mpsc::channel(1);
        let (reply, response) = oneshot::channel();
        let shared = Mutex::new(Shared {
            status: BridgeStatus {
                state: BridgeState::Starting,
                clients: 0,
                rx_bytes: 0,
                tx_bytes: 0,
                oldest_cursor: 0,
                last_rx_at: None,
            },
            output: VecDeque::new(),
        });
        sender
            .send(SerialWrite {
                bytes: b"abcd".to_vec(),
                receipt: Some(WriteReceipt {
                    cancel: CancellationToken::new(),
                    writing: Default::default(),
                    reply,
                    _operation: Arc::new(Arc::new(AsyncMutex::new(())).lock_owned().await),
                }),
            })
            .await
            .ok()
            .unwrap();
        drop(sender);
        serial_write(device, input, &shared).await.unwrap();
        let err = response.await.unwrap().unwrap_err();
        assert_eq!(
            err.get_ref()
                .unwrap()
                .downcast_ref::<PartialWrite>()
                .unwrap()
                .0,
            2
        );
        let mut data = Vec::new();
        observer.read_to_end(&mut data).await.unwrap();
        assert_eq!(data, b"ab");
    }
}
