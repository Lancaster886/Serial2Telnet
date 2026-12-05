//! In-process serial-to-Telnet bridges. Each handle owns one running bridge.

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
    sync::{broadcast, mpsc},
    task::{JoinError, JoinHandle},
    time::timeout,
};
use tokio_util::sync::CancellationToken;

pub use serialport::{DataBits, FlowControl, Parity, SerialPortInfo, StopBits, available_ports};

const OUTPUT_HISTORY_BYTES: usize = 256 * 1024;
const QUEUE_CHUNKS: usize = 128;
const CHUNK_SIZE: usize = 4096;
const WRITE_TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Clone, Debug, Deserialize, Serialize)]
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
}

/// A slice of the retained serial output, with byte offsets relative to this run.
pub struct Output {
    /// Offset of the first byte returned. It can jump if the reader fell behind.
    pub start: u64,
    pub end: u64,
    pub bytes: Vec<u8>,
}

struct Shared {
    status: BridgeStatus,
    output: VecDeque<u8>,
}

/// Owns a serial device and all Telnet connections until stopped or dropped.
pub struct Bridge {
    shared: Arc<Mutex<Shared>>,
    cancel: CancellationToken,
    task: Option<JoinHandle<()>>,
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
            },
            output: VecDeque::new(),
        }));
        let cancel = CancellationToken::new();
        let task = runtime.spawn(run(config, Arc::clone(&shared), cancel.clone()));
        Self {
            shared,
            cancel,
            task: Some(task),
        }
    }

    pub fn status(&self) -> BridgeStatus {
        self.shared.lock().unwrap().status.clone()
    }

    pub fn output_since(&self, offset: u64) -> Output {
        let shared = self.shared.lock().unwrap();
        let end = shared.status.rx_bytes;
        let oldest = end - shared.output.len() as u64;
        let start = offset.clamp(oldest, end);
        Output {
            start,
            end,
            bytes: shared
                .output
                .range((start - oldest) as usize..)
                .copied()
                .collect(),
        }
    }

    pub fn request_stop(&self) {
        let mut shared = self.shared.lock().unwrap();
        self.cancel.cancel();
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
        self.cancel.cancel();
    }
}

async fn run(config: BridgeConfig, shared: Arc<Mutex<Shared>>, cancel: CancellationToken) {
    let result = tokio::select! {
        biased;
        () = cancel.cancelled() => Ok(()),
        result = serve(config, &shared) => result,
    };
    // The service future and all its I/O have been dropped before publishing the final state.
    let mut shared = shared.lock().unwrap();
    shared.status.clients = 0;
    shared.status.state = match result {
        Err(error) if !cancel.is_cancelled() => BridgeState::Failed(error.to_string()),
        _ => BridgeState::Stopped,
    };
}

async fn serve(config: BridgeConfig, shared: &Mutex<Shared>) -> io::Result<()> {
    if config.device.trim().is_empty() || config.baud_rate == 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Choose a serial device and a nonzero baud rate",
        ));
    }
    let listener = listen(config.listen)
        .map_err(|error| io::Error::other(format!("Telnet {}: {error}", config.listen)))?;
    let serial = tokio_serial::SerialStream::open(
        &serialport::new(&config.device, config.baud_rate)
            .data_bits(config.data_bits)
            .stop_bits(config.stop_bits)
            .parity(config.parity)
            .flow_control(config.flow_control),
    )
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
    let (to_serial, input) = mpsc::channel(QUEUE_CHUNKS);
    tokio::select! {
        result = serial_read(read, &to_clients, shared) => result
            .map_err(|error| io::Error::other(format!("Serial {} read: {error}", config.device))),
        result = serial_write(write, input, shared) => result
            .map_err(|error| io::Error::other(format!("Serial {} write: {error}", config.device))),
        result = telnet::serve(listener, &to_clients, to_serial, |clients| {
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
    shared: &Mutex<Shared>,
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
            let mut shared = shared.lock().unwrap();
            let excess = (shared.output.len() + size).saturating_sub(OUTPUT_HISTORY_BYTES);
            shared.output.drain(..excess);
            shared.output.extend(data);
            shared.status.rx_bytes += size as u64;
        }
        if to_clients.receiver_count() != 0 {
            let _ = to_clients.send(telnet::escape(data));
        }
    }
}

async fn serial_write(
    mut serial: impl AsyncWrite + Unpin,
    mut input: mpsc::Receiver<Vec<u8>>,
    shared: &Mutex<Shared>,
) -> io::Result<()> {
    while let Some(data) = input.recv().await {
        timeout(WRITE_TIMEOUT, async {
            let mut remaining = data.as_slice();
            while !remaining.is_empty() {
                let size = serial.write(remaining).await?;
                if size == 0 {
                    return Err(io::Error::from(io::ErrorKind::WriteZero));
                }
                shared.lock().unwrap().status.tx_bytes += size as u64;
                remaining = &remaining[size..];
            }
            Ok(())
        })
        .await??;
    }
    Ok(())
}
