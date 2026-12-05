# 串口 Telnet 桥接器

**Linux 无 GUI 版**：支持 Debian、多路串口、Telnet、9 个 MCP 工具和 systemd。安装与 CH348 八路配置见 [Linux 服务版说明](docs/linux-headless.md)。基础 `pip install .` 不依赖 Qt；桌面环境使用 `pip install '.[gui]'`。

**Rust 桌面预览**：提供独立的原生窗口和串口–Telnet 桥接，构建和功能范围见 [Rust 预览说明](rust/README.md)。

一个 Windows 桌面工具：在一个窗口中把多个本地串口分别桥接成独立的 Telnet 服务，每个服务都支持多个客户端双向收发。

## 功能

- 枚举并选择本机串口，支持常见波特率、数据位、停止位、校验位和流控。
- 在指定地址和端口提供 Telnet 服务，多个客户端可以同时读写。
- Telnet 会话使用完整协议协商；ECHO、SGA、BINARY、终端类型和窗口尺寸等由协议库处理。串口应用数据保持为原始 `bytes`，数据中的 IAC 会按 Telnet 规范自动转义。
- Telnet 客户端常见的 `CRLF` 或标准 `CR NUL` 回车序列会在写入串口前归一为单个 `CR`，避免开发板 shell 将一次回车执行两次。
- 界面显示串口输出、收发字节数、客户端数量和当前连接命令；支持复制命令、保存终端文本、自动滚动和打开日志目录。
- 服务停止采用后台清理，避免在界面线程中等待网络或串口 I/O。
- 内置本地 MCP 服务：AI 按 COM 口加入已启动的桥接，执行命令并等待回复、增量读取历史、按提示自动回复；你通过 Telnet 同步观察。

## 界面与使用方式

在第一个标签页选择串口（例如 `COM3`），设置监听端口（例如 `7000`），点击“启动桥接”。要转发另一台设备，点击右上角“＋ 新建桥接”，在新标签页选择另一个串口（例如 `COM4`）和监听端口（例如 `7001`），再点击“启动桥接”。切换标签不会中断转发，关闭标签只停止该桥接。退出程序会停止所有桥接，下次打开会恢复各页配置，按需手动启动。

每页终端仅显示对应串口收到的数据；RX 是串口接收量，TX 是成功写入串口的客户端数据量。“保存文本”将当前页保留的输出导出为 UTF-8 文本，默认从用户文档目录选择保存位置。

点击“保存文本”会打开 Windows 系统的“另存为”对话框。点击顶部地址栏（或按 **Alt+D**），粘贴文件夹路径并按 **Enter**，即可进入该目录，再点击“保存”。

地址为 `127.0.0.1` 时，只允许当前电脑连接；地址为 `0.0.0.0` 时，会监听本机所有 IPv4 网卡，局域网客户端应使用这台电脑的实际 IPv4 地址连接，不能把 `0.0.0.0` 当作客户端目标地址。

## 安装与运行

要求 Python 3.11 或更高版本。以下命令在项目根目录执行，适用于 PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip install -e .
```

若 PowerShell 阻止激活脚本，可仅对当前进程执行 `Set-ExecutionPolicy -Scope Process Bypass` 后再激活，或直接用 `.venv\Scripts\python.exe` 替代下文的 `python`。

源码入口：

```powershell
python main.py
```

安装 editable package 后，也可使用模块入口：

```powershell
python -m serial_telnet_bridge
```

安装开发依赖并运行检查：

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest
python -m ruff check src tests main.py
```

## AI / MCP 接入

程序启动时默认同时提供 **Streamable HTTP MCP** 服务：

```text
http://127.0.0.1:8765/mcp
```

主窗口右上角点击 **MCP 服务**，可以配置监听 IPv4 地址、端口、Bearer Token 认证，以及“随主程序自动启动”。默认仅监听本机回环地址。设置随当前 Windows 用户保存。

- **保存配置**：保存下次启动使用的配置，不改变正在运行的服务。
- **保存并启动 / 保存并重启**：保存并立即应用。
- **启动 / 停止 MCP**：后台启停，不中断串口桥接和 Telnet；停止时结束已有 AI 会话。
- **复制地址**：复制正在运行的 MCP 连接 URL。监听 `0.0.0.0` 时显示本机地址，其他电脑使用这台电脑的实际局域网 IP。
- **Token**：支持生成、显示/隐藏、复制；启用后客户端须发送 `Authorization: Bearer <token>`，错误或缺失 Token 返回 HTTP 401。

在 AI 客户端中添加该 URL 的远程/HTTP MCP 服务即可。底部状态栏常驻显示状态和地址；MCP 端口被占用不会影响 Telnet 桥接。

使用顺序：

1. 在界面选择 COM 口、配置串口参数并启动桥接。
2. 使用 Telnet 连接该桥接，观察设备输出。
3. 告诉 AI：“设备在 COM3，请使用串口 MCP 检查……”。AI 使用 `serial_list`、`serial_attach` 加入该桥接，串口不会被重新打开。
4. AI 用 `serial_execute` 发送并等待回复，用 `serial_read` 读取历史或等待事件。
5. AI 调用 `serial_detach` 成功并明确告知停止操作后，你再进行输入。退出 AI 会话不会关闭串口或 Telnet。

更改 MCP 端口或禁用 MCP：

```powershell
python main.py --mcp-port 8766
python main.py --no-mcp
```

打包后的 exe 也接受相同参数。MCP 与 Telnet 使用不同监听端口。

串口工具、参数、完整交互示例及完成判定见 [MCP 使用说明](docs/mcp.md)。

另提供 `file_probe`、`file_transfer`、`file_cleanup`，支持主备 WebDAV 中转、串口协议探测、Base64 分块兜底、校验和中转自动清理。主窗口 **文件传输** 配置服务。详见 [文件传输说明](docs/file-transfer.md)。

确认设备为 POSIX shell 后，`serial_execute(execution_mode="posix")` 可返回真实退出码，并通过 `command_id` 在超时后继续跟踪，无需重发命令。`clean=true` 提供过滤 ANSI、规范化换行的可读输出，同时保留原始输出和字节游标。

## Telnet 客户端与防火墙

在服务所在电脑上，可使用 Windows Telnet Client：

```powershell
telnet 127.0.0.1 7000
```

若系统提示没有 `telnet` 命令，请在“启用或关闭 Windows 功能”中启用 **Telnet Client**，或使用 Xshell、PuTTY（Connection type 选择 Telnet）和 Ubuntu 的 `telnet` 命令等兼容客户端。监听 `0.0.0.0` 并允许其他设备访问时，还需要在 Windows Defender 防火墙中为所选 TCP 端口创建入站规则，并仅在可信网络配置文件中开放；公司网络还可能有额外的网关策略。

## 常见问题

### 串口打不开或没有数据

同一串口通常只能被一个程序独占打开。请关闭串口助手、IDE 监视器、设备升级工具和其他本桥接器实例，并确认端口、波特率、校验、停止位及流控与设备一致。拔插 USB 转串口设备后点击“刷新”。

### Telnet 中出现 `?`、乱码或控制字符

桥接的转发路径是原始字节，但终端显示按 UTF-8 解码，非 UTF-8 或不完整字节会以替代字符显示；保存终端文本也不是二进制抓包。需要检查原始字节时，请使用串口抓包/十六进制工具。不会按字符过滤 `?`，因为它可能是设备的合法输出；Telnet 协商和子协商由协议库解析，不会写入串口。Telnet 的 IAC 控制字节（`0xFF`）会按协议转义；使用普通 TCP 客户端、终端编码设置错误，或设备输出本身不是文本，都可能看起来像 `?` 或乱码。

### 日志在哪里

点击界面的“打开日志目录”最可靠。日志目录为 Qt 的应用数据目录下的 `logs`，文件名为 `serial_telnet_bridge.log`，按 2 MiB 轮转并保留最多 3 个备份。应用数据目录会随 Windows 用户和 Qt 的组织/应用名变化，不应手工假定为固定磁盘路径。

## Windows onedir 打包

先安装开发依赖（其中包含 PyInstaller），然后执行：

```powershell
packaging\build_windows.bat
```

脚本会在项目根目录清理并重建 `build` 与 `dist`，使用 onedir 模式产出 `dist\SerialTelnetBridge\SerialTelnetBridge.exe`。整个 `dist\SerialTelnetBridge` 目录都必须一起分发；不要只复制 exe。可选图标说明见 [assets/README.md](assets/README.md)。

## 已知限制

- 设备终端转发使用 Telnet；另提供可配置监听地址及 Bearer Token 的 MCP HTTP 服务。不提供 TLS、Telnet 认证、Web 管理、数据库或裸 TCP 转发模式。
- 多个客户端均可写入串口，不做控制权仲裁；并发输入可能在设备侧交错。
- 不自动修正设备的行结束符、不回显、不向 Telnet 补历史数据，也不承诺无限自动重连。MCP 保留每次桥接运行的最近 1 MiB 原始 RX 历史，溢出会报告丢失字节数。
- Telnet 是明文协议。不要在不可信网络中暴露设备控制端口。
- 本程序不是二进制终端或串口抓包器；界面文本展示可能无法保留非 UTF-8 字节的可视形式。

## 实板验收（10 步）

1. 准备已知可收发的真实串口设备及其驱动，关闭所有可能占用该端口的程序。
2. 将设备接入 Windows，记录设备管理器中的 COM 号，并确认设备串口参数。
3. 在项目根目录激活虚拟环境，执行 `python main.py`，确认主窗口正常打开。
4. 点击“刷新”，选择记录的 COM 端口，填入与设备一致的波特率、数据位、停止位、校验和流控。
5. 首次测试把监听地址设为 `127.0.0.1`、端口设为 `7000`，点击“启动桥接”，确认状态显示运行中且无错误。
6. 在同一电脑运行 `telnet 127.0.0.1 7000`（或以 PuTTY Telnet 方式连接），确认客户端数变为 1。
7. 让设备主动输出可识别内容，确认 Telnet 客户端和应用终端均收到内容，且 RX 计数增加。
8. 分别使用 Xshell、Windows Telnet 和 Ubuntu `telnet` 发送一条设备可安全响应的命令，确认设备收到并响应，TX 计数增加；验证输入字符不会重复回显，Tab 可触发板端补全，Backspace/Delete 不显示 `^H`，上下方向键可浏览命令历史，Enter 只执行一次命令。如有条件，再连接第二个客户端并确认两者都能收到设备输出。
9. 停止服务后将监听地址改为 `0.0.0.0`，按需创建 Windows 防火墙入站规则；从同一局域网另一台设备用 `telnet <本机IPv4> 7000` 连接并重复第 7、8 步。
10. 点击“停止桥接”，确认客户端断开、界面保持响应；点击“打开日志目录”并检查日志已生成，最后关闭程序并重新启动，确认配置可恢复。

## 许可证

本项目采用 [MIT License](LICENSE)。
