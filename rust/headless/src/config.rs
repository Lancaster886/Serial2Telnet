use std::{
    collections::HashSet,
    fs, io,
    net::{Ipv4Addr, SocketAddrV4},
    path::Path,
    time::Duration,
};

use bridge_core::{BridgeConfig, DataBits, FlowControl, Parity, StopBits};
use serde::Deserialize;

pub(crate) struct Config {
    pub(crate) bridges: Vec<BridgeConfig>,
    pub(crate) reconnect: Option<Duration>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct FileConfig {
    #[serde(default)]
    service: Service,
    bridges: Vec<Entry>,
}

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Service {
    reconnect_seconds: u64,
}

impl Default for Service {
    fn default() -> Self {
        Self {
            reconnect_seconds: 5,
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Entry {
    device: String,
    telnet_host: Option<Ipv4Addr>,
    telnet_port: Option<u16>,
    baudrate: Option<u32>,
    bytesize: Option<u8>,
    stopbits: Option<f64>,
    parity: Option<String>,
    flow_control: Option<String>,
}

impl Entry {
    fn into_bridge(self, index: usize) -> Result<BridgeConfig, String> {
        let device = self.device.trim().to_owned();
        if device.is_empty() {
            return Err("device must be a serial device path or name".into());
        }
        #[cfg(target_os = "linux")]
        if !device.starts_with("/dev/") {
            return Err("device must be an explicit /dev/ path".into());
        }
        let port = match self.telnet_port {
            Some(port) => port,
            None => u16::try_from(7000 + index).map_err(|_| "specify telnet_port")?,
        };
        if port == 0 {
            return Err("telnet_port must be between 1 and 65535".into());
        }
        let listen = SocketAddrV4::new(self.telnet_host.unwrap_or(Ipv4Addr::LOCALHOST), port);
        let mut config = BridgeConfig::new(device, listen);
        config.baud_rate = self.baudrate.unwrap_or(config.baud_rate);
        if config.baud_rate == 0 {
            return Err("baudrate must be nonzero".into());
        }
        config.data_bits = match self.bytesize.unwrap_or(8) {
            5 => DataBits::Five,
            6 => DataBits::Six,
            7 => DataBits::Seven,
            8 => DataBits::Eight,
            _ => return Err("bytesize must be 5, 6, 7, or 8".into()),
        };
        config.stop_bits = match self.stopbits.unwrap_or(1.0) {
            1.0 => StopBits::One,
            2.0 => StopBits::Two,
            _ => return Err("stopbits must be 1 or 2".into()),
        };
        config.parity = match self.parity.as_deref().unwrap_or("N") {
            "N" => Parity::None,
            "E" => Parity::Even,
            "O" => Parity::Odd,
            _ => return Err("parity must be N, E, or O".into()),
        };
        config.flow_control = match self.flow_control.as_deref().unwrap_or("none") {
            "none" => FlowControl::None,
            "rtscts" => FlowControl::Hardware,
            "xonxoff" => FlowControl::Software,
            _ => return Err("flow_control must be none, rtscts, or xonxoff".into()),
        };
        Ok(config)
    }
}

pub(crate) fn load(path: &Path) -> io::Result<Config> {
    let source = fs::read_to_string(path)
        .map_err(|error| io::Error::other(format!("{}: {error}", path.display())))?;
    parse(&source).map_err(|error| {
        io::Error::new(
            io::ErrorKind::InvalidData,
            format!("{}: {error}", path.display()),
        )
    })
}

fn parse(source: &str) -> Result<Config, String> {
    // Suppress the source excerpt so accidentally passing an old file never logs its credentials.
    let file: FileConfig = toml::from_str(source).map_err(|error| error.message().to_owned())?;
    if file.bridges.is_empty() {
        return Err("at least one [[bridges]] entry is required".into());
    }
    let reconnect = match file.service.reconnect_seconds {
        0 => None,
        seconds @ 1..=3600 => Some(Duration::from_secs(seconds)),
        _ => return Err("service.reconnect_seconds must be between 0 and 3600".into()),
    };
    let mut bridges: Vec<BridgeConfig> = Vec::new();
    let mut devices = HashSet::new();
    for (index, entry) in file.bridges.into_iter().enumerate() {
        let bridge = entry
            .into_bridge(index)
            .map_err(|error| format!("bridges[{}]: {error}", index + 1))?;
        let path =
            fs::canonicalize(&bridge.device).unwrap_or_else(|_| bridge.device.clone().into());
        if !devices.insert(path) {
            return Err(format!("duplicate device: {}", bridge.device));
        }
        if bridges.iter().any(|other| {
            bridge.listen.port() == other.listen.port()
                && (bridge.listen.ip() == other.listen.ip()
                    || bridge.listen.ip().is_unspecified()
                    || other.listen.ip().is_unspecified())
        }) {
            return Err(format!("conflicting Telnet address: {}", bridge.listen));
        }
        bridges.push(bridge);
    }
    Ok(Config { bridges, reconnect })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keeps_serial_settings_and_defaults_and_rejects_listener_conflicts() {
        let source = r#"
            [service]
            reconnect_seconds = 0
            [[bridges]]
            device = "/dev/serial2telnet-one"
            bytesize = 7
            stopbits = 2
            parity = "E"
            flow_control = "rtscts"
            [[bridges]]
            device = "/dev/serial2telnet-two"
        "#;
        let config = parse(source).unwrap();
        assert_eq!(config.reconnect, None);
        assert_eq!(config.bridges[0].data_bits, DataBits::Seven);
        assert_eq!(config.bridges[0].stop_bits, StopBits::Two);
        assert_eq!(config.bridges[0].parity, Parity::Even);
        assert_eq!(config.bridges[0].flow_control, FlowControl::Hardware);
        assert_eq!(config.bridges[1].listen, "127.0.0.1:7001".parse().unwrap());
        let conflict = format!("{source}\ntelnet_host = \"0.0.0.0\"\ntelnet_port = 7000\n");
        assert!(parse(&conflict).err().unwrap().contains("conflicting"));
    }
}
