# Serial2Telnet · 串口 Telnet 桥接器

通过 Telnet 访问本机串口，也可以直接在桌面窗口里操作设备。Windows 和 Linux 桌面版使用原生 Rust 界面；Linux 无界面版使用同一个桥接核心，不需要图形桌面或 Python。

## 下载和运行

从 [GitHub Releases](https://github.com/Lancaster886/Serial2Telnet/releases/latest) 下载对应平台的压缩包：

| 平台 | 压缩包标识 | 解压后运行 |
| --- | --- | --- |
| Windows x64 桌面版 | `windows-x86_64-desktop.zip` | 双击 `serial-telnet-desktop.exe` |
| Linux x86_64 桌面版 | `linux-x86_64-desktop.tar.gz` | `./serial-telnet-desktop`（需要 X11 或 Wayland 和 OpenGL） |
| Linux x86_64 无界面版 | `linux-x86_64-headless.tar.gz` | 编辑附带的 `config.example.toml`，运行 `./serial-telnet-headless --config ./config.example.toml` |

桌面版选择串口和波特率，按需修改 Telnet 监听地址与端口，然后点「连接」。点击终端即可输入；底栏可以复制 Telnet 命令。每个标签独立管理一路桥接，退出程序会停止所有桥接。右上角「MCP 设置」可以启用 Streamable HTTP 服务，默认关闭。

![Windows 桌面版](docs/design/desktop-windows.png)

请把桌面版解压到可写目录。串口、Telnet 和 MCP 设置保存在可执行文件同级的 **`Serial2Telnet.ron`**。退出程序后可复制整个目录迁移，升级时替换可执行文件即可保留设置。配置可能含 MCP Token 和 WebDAV 密码，请勿随程序转发给他人。

Linux 无界面版可用 `--list-ports` 枚举设备，用 `--config ./config.example.toml --check-config` 检查配置。需要常驻时，安装步骤见 [systemd 部署](deploy/linux/README.md)。

## 从 v0.4 升级

当前源码的桌面版可读取 v0.4 的串口、MCP 和 WebDAV 设置；已有 Rust 配置可从「MCP 设置 → 从 v0.4 导入配置」手动导入。先停止旧版桥接，避免两个程序争用串口。Linux 无界面版在指定 `[mcp]` 时启用与桌面相同的 MCP 和文件传输服务。**已发布的 v0.5.0 不含这些兼容更新**。详见[构建和兼容性说明](rust/README.md)。

详见 [构建、串口操作、MCP 与配置说明](rust/README.md) 和 [v0.6.0 发布说明](docs/releases/v0.6.0.md)。
