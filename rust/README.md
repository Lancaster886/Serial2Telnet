# 串口 Telnet 桥接器：构建与使用

- `bridge-core`：可在进程内使用的串口和 Telnet 核心，管理连接、收发计数和一段原始输出历史。
- `serial-telnet-desktop`：Windows / Linux 桌面程序，直接调用核心。关闭标签会停止该路桥接，退出窗口会停止所有桥接并释放串口和监听端口。重新打开时恢复配置，按需手动启动。
- `serial-telnet-headless`：无界面程序，使用同一个核心。Linux 上在前台运行，支持 SIGINT / SIGTERM 正常退出；需要常驻时可由 systemd 启动。

## 构建和运行桌面版

安装 Rust 1.88 或更新工具链。Windows 使用 MSVC 工具链和 Windows SDK；Linux 使用有 OpenGL、X11 或 Wayland 的桌面环境。Debian 上可以安装 `fonts-noto-cjk` 显示中文。

从仓库根目录执行：

```sh
cargo run --locked --manifest-path rust/Cargo.toml -p serial-telnet-desktop
cargo build --release --locked --manifest-path rust/Cargo.toml -p serial-telnet-desktop
```

Windows 产物为 `rust/target/release/serial-telnet-desktop.exe`，可双击打开。点击「串口」框选择设备，也可以在下拉菜单中刷新列表或手动输入串口名（如 `COM4` 或 `/dev/ttyUSB0`）。「波特率」框提供常用选项和自定义值。点击「连接」后，底栏显示实际监听地址，可点击「复制」获取 Telnet 命令。默认 Telnet 地址为 `127.0.0.1:7000`。

主界面可以直接编辑 Telnet 监听 IPv4 和端口。运行中修改不会踢掉已有客户端；停止并重新启动该标签的桥接后，新设置生效。端口填 `0` 可自动分配，连接命令会显示实际端口。

无需另开 Telnet 客户端：连接后点击深色「串口终端」即可直接操作设备。输入逐键发送，Enter 发送回车，Ctrl+C 发送中断字符，Ctrl+V 粘贴文本；复制请用「复制输出」，清空输出请右键点击「串口终端」标题。显示内容来自设备回显，密码等不回显的输入不会在本地显示。终端适合简单命令行操作，暂不提供全屏终端仿真。

```sh
cargo test --locked --manifest-path rust/Cargo.toml --workspace
```

## 桌面版 MCP 服务

桌面配置保存在可执行文件旁的 `Serial2Telnet.ron`，不依赖启动时的工作目录。桌面日志放在同级 `logs/`，WebDAV 待清理记录放在 `dav-pending/`。升级时保留这些文件和目录；搬迁前先退出程序。要沿用 v0.5.0 的桌面设置，可在首次启动前手动复制旧 `app.ron` 至新程序目录，命名为 `Serial2Telnet.ron`。Windows 旧文件在 `%APPDATA%\serial-telnet-bridge-rust\data\`；Linux 在 `${XDG_DATA_HOME:-$HOME/.local/share}/serial-telnet-bridge-rust/`。

点击主窗口右上角的「MCP 设置」。默认配置为 `http://127.0.0.1:8765/mcp`，首次使用时点击「保存并启动」。客户端选择 **Streamable HTTP** 连接方式。

- 「保存配置」仅保存设置；「保存并重启」应用新设置。启用「随桌面程序自动启动」后，下次打开程序会自动启动 MCP 服务。
- 可设置监听 IPv4 地址、端口和 Bearer Token。监听非回环地址时必须启用 Token；客户端通过 `Authorization: Bearer <token>` 发送。Token 和已填写的 WebDAV 凭据保存在程序旁的桌面配置文件中。
- 支持 `serial_list`、`serial_attach`、`serial_read`、`serial_send`、`serial_execute` 和 `serial_detach`。先启动相应的串口桥接，再通过 `serial_attach` 连接；MCP 和 Telnet 使用同一个串口和同一份 RX 历史。
- 停止或重启 MCP 会使旧会话失效，已有 Telnet 桥接继续运行。退出桌面程序时，两者都会停止。

MCP 文本会话支持 UTF-8、ASCII、Latin-1、GBK 和 GB18030，也可按原始十六进制收发。`serial_execute` 默认 raw 模式；确认是 POSIX shell 后指定 `execution_mode="posix"`，再根据 `command_completed` 和 `exit_code` 判断结果。超时后 `serial_read(command_id=…)` 继续跟踪，不会重发。`serial_read` 和 `serial_execute` 的 `clean=true` 额外返回清除 ANSI 控制序列的 `clean_output`。`serial_send` 可指定 `wait_for` 和可选 `trigger_command`：匹配新输出才发送回复，超时不发回复。

每路桥接保留最近 1 MiB 的原始接收数据。`serial_attach` 返回串口参数、Telnet 地址、游标和最后接收时间；`serial_read` 与 `serial_execute` 返回 `matched`、`timed_out`、`dropped_bytes` 和 `next_cursor`。显式指定 `cursor` 可重读并更新本会话游标；`tail_lines` 只查看，不推进游标。十六进制输出以空格分隔。短写返回 `partial_write` 和已写入字节数；驱动结果不确定时，`bytes_written` 为 `null`。桌面命令行支持 `--mcp-port PORT` 临时覆盖端口，`--no-mcp` 跳过本次自动启动。

**文件传输**：在「MCP 设置 → 文件传输 · WebDAV」保存主、备服务后重启 MCP。已 attach 且确认是 POSIX shell 时，`file_probe(session_id)` 探测板端工具；`file_transfer(session_id, direction, local_path, remote_path)` 以 `to_board` 或 `from_board` 传输，默认不覆盖目标。`local_path` 指运行桥接程序的机器，`remote_path` 为板端绝对路径。先使用已配置的 WebDAV 服务；若板端无法访问，或未配置服务，使用 XMODEM 或 Base64 分块。校验大小和 SHA-256（或 MD5）后发布到目标路径。WebDAV Basic 凭据可能出现在板端串口回显中。`file_cleanup()` 只重试本程序登记的临时对象；设备端上传结果未确定时，先确认上传已停止。

## 运行 Linux 无界面版

单独构建无界面程序时不需要桌面运行环境：

```sh
cargo build --release --locked --manifest-path rust/Cargo.toml -p serial-telnet-headless
rust/target/release/serial-telnet-headless --list-ports
```

示例 `config.toml`（串口名替换为实际设备）：

```toml
[service]
reconnect_seconds = 5 # 设为 0 可关闭重试

[[bridges]]
device = "/dev/ttyUSB0"
telnet_host = "127.0.0.1"
telnet_port = 7000
baudrate = 115200
bytesize = 8
stopbits = 1
parity = "N"
flow_control = "none"
```

每个 `[[bridges]]` 表配置一路桥接。某一路启动失败只影响自身，并按配置重试同一个设备路径。`--check-config` 检查配置而不打开设备或监听端口：

```sh
rust/target/release/serial-telnet-headless --config ./config.toml --check-config
rust/target/release/serial-telnet-headless --config ./config.toml
```

## 与 v0.4 的兼容性

没有 Rust 配置时，桌面版尝试从 Windows 当前用户注册表或 Linux 用户的 Qt `.conf` 导入 v0.4 串口、Telnet、自动滚动、MCP 和 WebDAV 设置。已有 Rust 配置时可在 MCP 设置中显式导入：添加没有的桥接，原有桥接继续运行，MCP 表单需保存后才生效。不会迁移窗口位置或历史日志。右键「串口终端」标题可保存当前终端文本、打开日志目录或清空输出。

Mark/Space 校验和 1.5 停止位由系统串口接口设置，取决于驱动支持；1.5 停止位需要 5 数据位。DSR/DTR 硬件握手支持 Windows；Linux 不会将它静默替换成无流控。

无界面版支持 v0.4 的 `[mcp]`、`[[webdav]]` 和 `service.state_directory`。未配置 `[mcp]` 时保持仅 Telnet。示例见 [config.example.toml](../deploy/linux/config.example.toml)。修改配置后重启服务。

Linux 端到端回归：构建 headless 后运行 `python3 rust/headless/tests/compatibility.py rust/target/debug/serial-telnet-headless`。测试使用临时伪串口、本地 HTTP 服务和系统 `sh`、`curl`、`base64` 等工具，不需要物理设备。
