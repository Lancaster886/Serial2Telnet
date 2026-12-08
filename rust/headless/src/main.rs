mod config;

use std::{io, path::PathBuf, process::ExitCode, time::Duration};

use bridge_core::{Bridge, BridgeConfig, BridgeState};
use tokio::{
    runtime::Handle,
    time::{self, Instant, MissedTickBehavior},
};

const USAGE: &str = "Usage: serial-telnet-headless --config FILE [--check-config]\n       serial-telnet-headless --list-ports";

#[tokio::main(flavor = "current_thread")]
async fn main() -> ExitCode {
    match run().await {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}

async fn run() -> io::Result<()> {
    let mut args = std::env::args_os().skip(1);
    match args.next().as_deref().and_then(|arg| arg.to_str()) {
        Some("--help" | "-h") if args.next().is_none() => println!("{USAGE}"),
        Some("--list-ports") if args.next().is_none() => {
            for port in bridge_core::available_ports().map_err(io::Error::other)? {
                println!("{}", port.port_name);
            }
        }
        Some("--config") => {
            let path = args.next().map(PathBuf::from).ok_or_else(usage_error)?;
            let check = match args.next() {
                None => false,
                Some(flag) if flag == "--check-config" && args.next().is_none() => true,
                _ => return Err(usage_error()),
            };
            let config = config::load(&path)?;
            if check {
                println!("Valid configuration: {} bridge(s)", config.bridges.len());
            } else {
                serve(config).await?;
            }
        }
        _ => return Err(usage_error()),
    }
    Ok(())
}

fn usage_error() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, USAGE)
}

struct Slot {
    config: BridgeConfig,
    bridge: Option<Bridge>,
    last_state: BridgeState,
    retry_at: Option<Instant>,
}

impl Slot {
    fn poll(&mut self, handle: &Handle, now: Instant, reconnect: Option<Duration>) {
        if let Some(bridge) = &self.bridge {
            let state = bridge.status().state;
            if state != self.last_state {
                match &state {
                    BridgeState::Running(address) => {
                        println!("{} -> Telnet {address}", self.config.device)
                    }
                    BridgeState::Failed(error) => {
                        eprintln!("{error}");
                        self.bridge = None;
                        self.retry_at = reconnect.map(|delay| now + delay);
                    }
                    _ => (),
                }
                self.last_state = state;
            }
        }
        if self.retry_at.is_some_and(|due| now >= due) {
            self.retry_at = None;
            self.last_state = BridgeState::Starting;
            self.bridge = Some(Bridge::start(self.config.clone(), handle));
        }
    }
}

async fn serve(config: config::Config) -> io::Result<()> {
    #[cfg(unix)]
    let shutdown = {
        use tokio::signal::unix::{SignalKind, signal};
        let (mut interrupt, mut terminate) = (
            signal(SignalKind::interrupt())?,
            signal(SignalKind::terminate())?,
        );
        async move {
            tokio::select! {
                _ = interrupt.recv() => (),
                _ = terminate.recv() => (),
            }
            Ok::<(), io::Error>(())
        }
    };
    #[cfg(not(unix))]
    let shutdown = tokio::signal::ctrl_c();

    let handle = Handle::current();
    let bridges = serial_mcp::Bridges::default();
    let cancel = tokio_util::sync::CancellationToken::new();
    let mut service = if let Some(mcp) = config.mcp {
        let (ready, started) = tokio::sync::oneshot::channel();
        let task = tokio::spawn(serial_mcp::serve(
            mcp,
            bridges.clone(),
            cancel.clone(),
            ready,
        ));
        if started.await.is_err() {
            return task.await?;
        }
        Some(task)
    } else {
        None
    };
    let mut slots: Vec<_> = config
        .bridges
        .into_iter()
        .map(|config| Slot {
            config,
            bridge: None,
            last_state: BridgeState::Stopped,
            retry_at: Some(Instant::now()),
        })
        .collect();
    let mut tick = time::interval(Duration::from_millis(100));
    tick.set_missed_tick_behavior(MissedTickBehavior::Delay);
    tokio::pin!(shutdown);
    let result = loop {
        tokio::select! {
            biased;
            result = &mut shutdown => break result,
            result = async { service.as_mut().unwrap().await }, if service.is_some() => {
                service = None;
                break result.map_err(io::Error::other).and_then(|r| r);
            }
            _ = tick.tick() => {
                let now = Instant::now();
                for slot in &mut slots {
                    slot.poll(&handle, now, config.reconnect);
                }
                if service.is_some() {
                    *bridges.write().unwrap() = slots.iter().filter_map(|slot| slot.bridge.as_ref().map(Bridge::connection)).collect();
                }
            }
        }
    };
    cancel.cancel();
    for bridge in slots.iter().filter_map(|slot| slot.bridge.as_ref()) {
        bridge.request_stop();
    }
    for bridge in slots.iter_mut().filter_map(|slot| slot.bridge.as_mut()) {
        if let Err(error) = bridge.stop().await {
            eprintln!("Bridge stopped unexpectedly: {error}");
        }
    }
    if let Some(task) = service {
        task.await??;
    }
    result
}
