//! Import Qt's per-user settings on first launch. Never modify the old store.
use crate::{BridgeConfig, DataBits, FlowControl, Parity, StopBits, default_config, mcp};
use std::collections::HashMap;

pub(crate) struct Profiles {
    pub tabs: Vec<(BridgeConfig, bool)>,
    pub mcp: mcp::Config,
}

pub(crate) fn load() -> Option<Profiles> {
    parse(&read()?)
}

fn parse(values: &HashMap<String, String>) -> Option<Profiles> {
    if values.is_empty() {
        return None;
    }
    let get = |key: &str| values.get(key).map(String::as_str);
    let count = get("bridges/size")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(0)
        .min(1024);
    let mut tabs = Vec::new();
    for i in 0..count.max(1) {
        let prefix = if count > 0 {
            format!("bridges/{}/", i + 1)
        } else {
            String::new()
        };
        let field = |k: &str| get(&format!("{prefix}{k}"));
        let mut c = default_config(field("telnet/port").unwrap_or("7000").parse().ok()?);
        c.listen
            .set_ip(field("telnet/host").unwrap_or("127.0.0.1").parse().ok()?);
        c.device = field("serial/port").unwrap_or("").to_owned();
        c.baud_rate = field("serial/baudrate").unwrap_or("115200").parse().ok()?;
        c.data_bits = match field("serial/bytesize").unwrap_or("8") {
            "5" => DataBits::Five,
            "6" => DataBits::Six,
            "7" => DataBits::Seven,
            "8" => DataBits::Eight,
            _ => return None,
        };
        c.stop_bits = match field("serial/stopbits")
            .unwrap_or("1")
            .parse::<f64>()
            .ok()?
        {
            1.0 => StopBits::One,
            1.5 => StopBits::OnePointFive,
            2.0 => StopBits::Two,
            _ => return None,
        };
        c.parity = match field("serial/parity").unwrap_or("N") {
            "N" => Parity::None,
            "E" => Parity::Even,
            "O" => Parity::Odd,
            "M" => Parity::Mark,
            "S" => Parity::Space,
            _ => return None,
        };
        c.flow_control = match field("serial/flow_control").unwrap_or("none") {
            "none" => FlowControl::None,
            "rtscts" => FlowControl::Hardware,
            "xonxoff" => FlowControl::Software,
            "dsrdtr" => FlowControl::DsrDtr,
            _ => return None,
        };
        let follow = field(if count == 0 {
            "ui/auto_scroll"
        } else {
            "auto_scroll"
        })
        .is_none_or(truth);
        tabs.push((c, follow));
    }
    let mut mcp = mcp::Config {
        host: get("mcp/host").unwrap_or("127.0.0.1").parse().ok()?,
        port: get("mcp/port").unwrap_or("8765").parse().ok()?,
        auth_enabled: get("mcp/auth_enabled").is_some_and(truth),
        token: get("mcp/token").unwrap_or("").to_owned(),
        auto_start: get("mcp/auto_start").is_some_and(truth),
        ..Default::default()
    };
    for i in 0..2 {
        let field = |k: &str| {
            get(&format!("transfer/dav{i}/{k}"))
                .unwrap_or("")
                .to_owned()
        };
        let ep = mcp::Endpoint {
            url: field("url"),
            username: field("username"),
            password: field("password"),
        };
        if !ep.url.is_empty() {
            mcp.webdav.push(ep);
        }
    }
    Some(Profiles { tabs, mcp })
}

fn truth(s: &str) -> bool {
    matches!(s.to_ascii_lowercase().as_str(), "true" | "1" | "yes" | "on")
}

#[cfg(windows)]
fn read() -> Option<HashMap<String, String>> {
    use winreg::{RegKey, enums::*};
    fn visit(key: &RegKey, prefix: &str, out: &mut HashMap<String, String>) {
        for (name, value) in key.enum_values().flatten() {
            let s = match value.vtype {
                REG_DWORD => key.get_value::<u32, _>(&name).ok().map(|n| n.to_string()),
                REG_SZ | REG_EXPAND_SZ => key.get_value::<String, _>(&name).ok(),
                _ => None,
            };
            if let Some(s) = s {
                out.insert(format!("{prefix}{name}"), s);
            }
        }
        for name in key.enum_keys().flatten() {
            if let Ok(child) = key.open_subkey(&name) {
                visit(&child, &format!("{prefix}{name}/"), out);
            }
        }
    }
    let key = RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey("Software\\SerialTelnetBridge\\串口 Telnet 桥接器")
        .ok()?;
    let mut out = HashMap::new();
    visit(&key, "", &mut out);
    Some(out)
}

#[cfg(not(windows))]
fn read() -> Option<HashMap<String, String>> {
    let dir = std::env::var_os("XDG_CONFIG_HOME")
        .map(std::path::PathBuf::from)
        .or_else(|| {
            std::env::var_os("HOME").map(|h| std::path::PathBuf::from(h).join(".config"))
        })?;
    let text =
        std::fs::read_to_string(dir.join("SerialTelnetBridge/串口 Telnet 桥接器.conf")).ok()?;
    let mut out = HashMap::new();
    let mut section = "";
    for line in text.lines() {
        let line = line.trim();
        if let Some(s) = line.strip_prefix('[').and_then(|s| s.strip_suffix(']')) {
            section = s;
        } else if let Some((key, value)) = line.split_once('=') {
            let prefix = if section == "General" {
                String::new()
            } else {
                format!("{section}/")
            };
            let value = value
                .strip_prefix('"')
                .and_then(|v| v.strip_suffix('"'))
                .unwrap_or(value);
            out.insert(
                format!("{prefix}{}", key.trim().replace('\\', "/")),
                value
                    .strip_prefix("@@")
                    .map(|v| format!("@{v}"))
                    .unwrap_or_else(|| value.to_owned())
                    .replace("\\\\", "\\")
                    .replace("\\\"", "\""),
            );
        }
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn reads_numbered_qsettings_profiles_and_mcp_secrets_without_reordering() {
        let fields = [
            ("bridges/size", "2"),
            ("bridges/1/serial/port", "COM9"),
            ("bridges/1/auto_scroll", "false"),
            ("bridges/2/serial/port", "COM2"),
            ("bridges/2/serial/parity", "M"),
            ("mcp/auth_enabled", "true"),
            ("mcp/token", "unchanged-token"),
            ("transfer/dav0/url", "https://dav.example/path"),
            ("transfer/dav0/password", "@pw"),
        ];
        let legacy = parse(
            &fields
                .into_iter()
                .map(|(k, v)| (k.into(), v.into()))
                .collect(),
        )
        .unwrap();
        assert_eq!(legacy.tabs[0].0.device, "COM9");
        assert!(!legacy.tabs[0].1);
        assert_eq!(legacy.tabs[1].0.parity, Parity::Mark);
        assert!(legacy.tabs[1].1);
        assert!(legacy.mcp.auth_enabled);
        assert_eq!(legacy.mcp.token, "unchanged-token");
        assert_eq!(legacy.mcp.webdav[0].password, "@pw");
    }
}
