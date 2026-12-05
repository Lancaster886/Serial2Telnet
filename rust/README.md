# 串口 Telnet 桥接器：Rust 预览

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

Windows 产物为 `rust/target/release/serial-telnet-desktop.exe`，可双击打开。选择或手动输入串口名（如 `COM4` 或 `/dev/ttyUSB0`），点击「启动桥接」，再以 Telnet 客户端连接窗口显示的地址。默认仅监听 `127.0.0.1:7000`。窗口显示串口输出；发送数据仍使用 Telnet 客户端。

```sh
cargo test --locked --manifest-path rust/Cargo.toml --workspace
```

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

## 预览范围

目前预览支持多路桥接、基本 Telnet 协商、常用串口参数和终端输出。MCP、文件传输、旧版配置导入以及 1.5 停止位、Mark/Space 校验和 DSR/DTR 流控仍需迁移。原 Python 服务配置中的 `[mcp]`、`[[webdav]]` 和 `service.state_directory` 在 Rust 无界面版中不受支持。两版使用同一串口时须先停止其中一个。
