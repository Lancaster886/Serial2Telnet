# Debian 无 GUI 服务版

支持 Python 3.11+，适用于 Debian 13 x86_64。无 Qt、PySide6、X11 或桌面会话依赖。
复用现有串口、Telnet、MCP 九个工具和文件传输逻辑；CH348 驱动由系统提供。

## 安装

将发布的 Linux 源码包解压到主机，进入解压目录：

```sh
sudo sh deploy/linux/install.sh
```

安装器创建 `/opt/serial-telnet-bridge/venv`、`serialbridge` 服务用户及 systemd 单元。
已有配置不会覆盖。它不会自动启动八路示例串口。

## 确认设备名并配置

```sh
/opt/serial-telnet-bridge/venv/bin/serial-telnet-bridge --list-ports
ls -l /dev/ttyCH* /dev/ttyUSB* /dev/serial/by-id/ 2>/dev/null
sudo nano /etc/serial-telnet-bridge/config.toml
sudo nano /etc/serial-telnet-bridge/credentials.env
```

示例 `/dev/ttyCH9344USB0` 到 `7` 仅是占位，必须换成你的驱动实际生成的节点。
自定义驱动的节点不一定出现在 pyserial 枚举中；可直接配置已经确认的 `/dev/...` 路径。
服务用户需要这些节点的读写权限，默认加入 Debian 的 `dialout` 组。

每个 `[[bridges]]` 指定 `device`、`telnet_port`，可独立设置 `baudrate`、`bytesize`、
`stopbits`、`parity`、`flow_control`。默认 115200、8N1、无流控。
八路示例 Telnet 端口为 11023–11030，MCP 为 8765。

`mcp.allowed_hosts` 填入客户端使用的服务器实际 IP 或域名（不带端口），
例如 `["192.168.1.10", "debian.lan"]`。`0.0.0.0` 是监听地址，不是客户端连接地址。
凭据文件中填入自己生成的 MCP Token。
发布包不提供 WebDAV 服务、地址或账号，默认不启用 WebDAV。
需要网络文件中转时，请自行搭建支持 PUT、GET、DELETE 和 Basic 认证的 WebDAV 服务，
确保主机和板端能访问，再取消示例 `[[webdav]]` 的注释，填写自己的 URL、用户名，
并在凭据文件中设置对应密码。最多配置两个端点，按配置顺序使用。
未配置 WebDAV 不影响串口、Telnet 和 MCP 命令操作；当前版本的文件传输会返回
`webdav_unavailable`。串口兜底用于主机可访问已配置 WebDAV、而板端不能使用它的情况。

```sh
sudo sh -c 'set -a; . /etc/serial-telnet-bridge/credentials.env; set +a; /opt/serial-telnet-bridge/venv/bin/serial-telnet-bridge --check-config'
sudo systemctl enable --now serial-telnet-bridge
sudo systemctl status serial-telnet-bridge
sudo journalctl -u serial-telnet-bridge -f
```

配置检查验证结构和冲突，不会打开设备。修改配置后 `sudo systemctl restart serial-telnet-bridge`。
SIGINT/SIGTERM 会结束 MCP 会话、关闭 Telnet 和串口。

## 使用

Telnet：`telnet 主机IP 11023`。MCP：`http://主机IP:8765/mcp`，
客户端附带 `Authorization: Bearer <Token>`。
AI 按你指定的 `/dev/...` 调用 serial_attach，绝不按顺序猜测要操作的设备。
Telnet 沿用观察约定：AI 操作时用户只观察，AI 明确结束后用户输入。

每路独立启停，某一路缺失不会阻止其他串口与 MCP 启动。
`service.reconnect_seconds=5` 会重试**同一个配置路径**，0 关闭重试。
重连后旧 AI 会话仍指向已断开的连接，必须重新 attach；不会重放命令。
设备节点路径若被系统重新分配，需要重新确认物理端口对应关系。

文件传输的 `local_path` 指 **Debian 主机文件系统**，不是 Windows 电脑。
服务用户可在 `/var/lib/serial-telnet-bridge` 读写文件；清理日志也保存在此目录。
完整传输行为见 [文件传输](file-transfer.md)。

## 源码运行和桌面版依赖

```sh
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/python -m serial_telnet_bridge.headless --config /path/to/config.toml
```

基础安装不再依赖 PySide6。Windows/桌面源码用户使用 `pip install '.[gui]'`，
开发测试使用 `pip install '.[dev]'`；原 requirements.txt 的桌面安装方式仍有效。

## 验证范围

提供 Linux PTY 集成测试，覆盖八路串口、真实 Telnet/MCP 通信及重连后旧会话隔离。
已在 WSL Ubuntu x86_64、Python 3.12 的无 Qt 虚拟环境运行通过；还验证了单路故障隔离、
文件清理接口，以及独立服务进程收到 SIGTERM 后释放监听端口。
另已在 Debian 13 x86_64 / Python 3.13 上验证 CH348 八路打开、MCP/Telnet 访问、
systemd 停止及启动，以及一路 Ingenic T33 的命令执行和 WebDAV 二进制双向传输。
整机重启、CH348 物理拔插恢复尚未实测。
