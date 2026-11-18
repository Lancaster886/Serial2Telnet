# 串口 Telnet 桥接器

一个 Windows 桌面工具：在一个窗口中把多个本地串口分别桥接成独立的 Telnet 服务，每个服务都支持多个客户端双向收发。

## 功能

- 枚举并选择本机串口，支持常见波特率、数据位、停止位、校验位和流控。
- 在指定地址和端口提供 Telnet 服务，多个客户端可以同时读写。
- Telnet 会话使用完整协议协商；ECHO、SGA、BINARY、终端类型和窗口尺寸等由协议库处理。串口应用数据保持为原始 `bytes`，数据中的 IAC 会按 Telnet 规范自动转义。
- Telnet 客户端常见的 `CRLF` 或标准 `CR NUL` 回车序列会在写入串口前归一为单个 `CR`，避免开发板 shell 将一次回车执行两次。
- 界面显示串口输出、收发字节数、客户端数量和当前连接命令；支持复制命令、保存终端文本、自动滚动和打开日志目录。
- 服务停止采用后台清理，避免在界面线程中等待网络或串口 I/O。

## 界面与使用方式

在第一个标签页选择串口（例如 `COM3`），设置监听端口（例如 `7000`），点击“启动桥接”。要转发另一台设备，点击右上角“＋ 新建桥接”，在新标签页选择另一个串口（例如 `COM4`）和监听端口（例如 `7001`），再点击“启动桥接”。切换标签不会中断转发，关闭标签只停止该桥接。退出程序会停止所有桥接，下次打开会恢复各页配置，按需手动启动。

每页终端仅显示对应串口收到的数据；RX 是串口接收量，TX 是成功写入串口的客户端数据量。“保存文本”将当前页保留的输出导出为 UTF-8 文本，默认从用户文档目录选择保存位置。

保存时可以直接在“地址”栏粘贴文件夹路径，按 **Enter** 或点击“前往”打开该目录，再点击“保存”。**Ctrl+L** 可随时选中地址栏。从 Windows 资源管理器复制的带双引号路径也可以直接粘贴。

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

- 只提供 Telnet，不提供 TLS、认证、Web 管理、数据库或裸 TCP 模式。
- 多个客户端均可写入串口，不做控制权仲裁；并发输入可能在设备侧交错。
- 不自动修正设备的行结束符、不回显、不补历史数据，也不承诺无限自动重连。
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
