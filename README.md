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

Linux 无界面版可用 `--list-ports` 枚举设备，用 `--config ./config.example.toml --check-config` 检查配置。需要常驻时，安装步骤见 [systemd 部署](deploy/linux/README.md)。

## 从 v0.4 升级

v0.5 起以 Rust 版为主。旧 Python 配置不会自动导入，请按新示例重新配置，并在启动新版桥接前释放旧版占用的串口。无界面版目前只提供 Telnet；依赖无界面 MCP、文件传输或旧串口参数的用户可继续使用 [v0.4.0](https://github.com/Lancaster886/Serial2Telnet/releases/tag/v0.4.0)。

详见 [构建、串口操作、MCP 与配置说明](rust/README.md) 和 [v0.5.0 发布说明](docs/releases/v0.5.0.md)。
