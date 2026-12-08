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

点击主窗口右上角的「MCP 设置」。默认配置为 `http://127.0.0.1:8765/mcp`，首次使用时点击「保存并启动」。客户端选择 **Streamable HTTP** 连接方式。

- 「保存配置」仅保存设置；「保存并重启」应用新设置。启用「随桌面程序自动启动」后，下次打开程序会自动启动 MCP 服务。
- 可设置监听 IPv4 地址、端口和 Bearer Token。监听非回环地址时必须启用 Token；客户端通过 `Authorization: Bearer <token>` 发送。Token 保存在当前用户的桌面配置中。
- 支持 `serial_list`、`serial_attach`、`serial_read`、`serial_send`、`serial_execute` 和 `serial_detach`。先启动相应的串口桥接，再通过 `serial_attach` 连接；MCP 和 Telnet 使用同一个串口和同一份 RX 历史。
- 停止或重启 MCP 会使旧会话失效，已有 Telnet 桥接继续运行。退出桌面程序时，两者都会停止。

Rust 版目前支持 UTF-8、ASCII 和 Latin-1、文本和十六进制收发，以及 `serial_execute` 的原始命令模式（正则、静默或超时结束等待）。Python 版的 POSIX 退出码跟踪、条件触发发送、清理终端输出选项和文件传输尚未迁移。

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

目前支持多路桥接、基本 Telnet 协商、常用串口参数和终端输出。旧版配置导入以及 1.5 停止位、Mark/Space 校验和 DSR/DTR 流控尚未支持。Rust 无界面版暂不提供 MCP，原 Python 服务配置中的 `[mcp]`、`[[webdav]]` 和 `service.state_directory` 不受支持。两版使用同一串口时须先停止其中一个。
