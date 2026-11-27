#!/bin/sh
set -eu
if [ "$(id -u)" != 0 ]; then
    echo "Run with sudo: sudo sh deploy/linux/install.sh" >&2
    exit 1
fi
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
apt-get update
apt-get install -y python3 python3-venv
if ! getent passwd serialbridge >/dev/null; then
    useradd --system --user-group --home-dir /var/lib/serial-telnet-bridge \
        --shell /usr/sbin/nologin serialbridge
fi
usermod -a -G dialout serialbridge
mkdir -p /opt/serial-telnet-bridge /etc/serial-telnet-bridge
python3 -m venv /opt/serial-telnet-bridge/venv
/opt/serial-telnet-bridge/venv/bin/pip install "$ROOT"
for pair in config.example.toml:config.toml credentials.example.env:credentials.env; do
    src=${pair%%:*}
    dst=${pair#*:}
    if [ ! -e "/etc/serial-telnet-bridge/$dst" ]; then
        install -m 640 -o root -g serialbridge "$ROOT/deploy/linux/$src" \
            "/etc/serial-telnet-bridge/$dst"
    fi
done
install -m 644 "$ROOT/deploy/linux/serial-telnet-bridge.service" /etc/systemd/system/
install -d -m 750 -o serialbridge -g serialbridge /var/lib/serial-telnet-bridge
systemctl daemon-reload
echo "Installed. Edit /etc/serial-telnet-bridge/config.toml and credentials.env first."
echo "Then: sudo systemctl enable --now serial-telnet-bridge"
