#!/bin/sh
set -eu
if [ "$(id -u)" != 0 ]; then
    echo "Run with sudo: sudo sh install.sh [path/to/serial-telnet-headless]" >&2
    exit 1
fi
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BIN=${1:-"$HERE/serial-telnet-headless"}
if [ ! -x "$BIN" ]; then
    echo "Missing executable: $BIN" >&2
    exit 1
fi
CONFIG=/etc/serial-telnet-bridge/config.toml
if [ -e "$CONFIG" ]; then
    "$BIN" --config "$CONFIG" --check-config
else
    "$BIN" --config "$HERE/config.example.toml" --check-config
fi
if ! getent passwd serialbridge >/dev/null; then
    useradd --system --user-group --home-dir /var/lib/serial-telnet-bridge \
        --shell /usr/sbin/nologin serialbridge
fi
usermod -a -G dialout serialbridge
mkdir -p /opt/serial-telnet-bridge /etc/serial-telnet-bridge
install -m 755 "$BIN" /opt/serial-telnet-bridge/serial-telnet-headless
if [ ! -e "$CONFIG" ]; then
    install -m 640 -o root -g serialbridge "$HERE/config.example.toml" "$CONFIG"
fi
install -m 644 "$HERE/serial-telnet-bridge.service" /etc/systemd/system/
systemctl daemon-reload
echo "Installed. Edit /etc/serial-telnet-bridge/config.toml first."
echo "Then: sudo systemctl enable --now serial-telnet-bridge"
