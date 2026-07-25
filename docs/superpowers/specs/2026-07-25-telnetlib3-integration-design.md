# 基于 telnetlib3 的完整 Telnet 协议集成设计

## 背景

当前桥接器使用自写的增量 IAC 解析器，只过滤 Telnet 命令并拒绝所有选项协商。普通字节（包括 Tab `0x09`）能够原样进入串口，但由于服务端没有正确协商终端模式，不同客户端会退回不同的本地行编辑行为：

- Xshell 和 Ubuntu `telnet` 不能把 Tab、退格等按键按预期实时送到板端 Shell。
- Windows Telnet 同时进行本地回显，而板端 Shell 也会回显，造成输入字符重复。
- 现有实现如果继续扩展 ECHO、SGA、LINEMODE、TTYPE、NAWS、BINARY 等选项，容易形成不完整或不兼容的 Telnet 状态机。

因此不再扩展自写 Telnet 协议实现，改为集成成熟开源库 `telnetlib3`。

## 目标

1. 使用成熟库完整解析 Telnet 命令、选项协商和子协商，不再自行维护 Telnet 标准状态机。
2. 让 Xshell、Windows Telnet 和 Ubuntu Telnet 进入适合交互式串口 Shell 的逐字符模式。
3. 保持 Tab、退格、方向键、命令历史等终端输入在协议解析后以原始字节写入串口。
4. 保持串口到客户端的数据为原始字节，并由协议库完成 IAC 转义。
5. 保持现有多客户端、慢客户端隔离、启动回滚、后台停止和统计语义。
6. 保持现有 Telnet CRLF/CR-NUL 到单个 CR 的输入归一化行为。
7. 继续支持 Windows 10/11、Python 3.11+ 和 PyInstaller onedir 打包。

## 非目标

- 不增加认证、TLS、Web 管理、数据库或裸 TCP 模式。
- 不启用 MCCP 压缩、MUD 专用扩展或其他与串口 Shell 无关的应用功能。
- 不根据可见字符 `?` 做过滤。ASCII `?`（`0x3F`）是合法应用数据；Telnet 控制序列必须由协议解析器识别，而不是按显示字符删除。
- 不在桥接器内实现命令行编辑、Tab 补全或本地回显；这些行为仍由客户端终端和板端 Shell 配合完成。

## 依赖选择

采用 `telnetlib3>=4.0.5,<5`：

- PyPI 4.0.5 支持 Python 3.9+，覆盖本项目的 Python 3.11+ 目标。
- ISC 许可证与本项目兼容。
- 提供 asyncio Telnet 服务端、原始字节模式以及 ECHO、SGA、BINARY、TTYPE、NAWS、LINEMODE、CHARSET、NEW_ENVIRON 等 RFC 实现。
- Windows 为官方支持平台。
- 写出时自动转义 IAC，读取时只向应用层提供协议解析后的带内数据。

不选择 `asynctelnet`，因为其最新 PyPI 发布停留在 2021 年。不选择 Twisted，因为其依赖规模、reactor 生命周期和 Qt 集成成本明显超过本项目需要。

## 架构

### 对外接口保持不变

`serial_telnet_bridge.telnet_server.TelnetServer` 继续向 `Controller` 提供现有同步接口：

- `start(config, on_client_data, on_client_count, on_error)`
- `broadcast(serial_data)`
- `stop(join_timeout=...)`
- `is_listening`
- `bound_address`

Controller、SerialWorker 和 GUI 不感知 asyncio，也不直接依赖 `telnetlib3` 类型。

### 内部运行模型

`TelnetServer` 在专用后台线程中创建并运行一个 asyncio 事件循环。启动时通过 `telnetlib3.create_server()` 创建服务端，关闭时在线程安全地调度异步清理，并在限定时间内等待事件循环线程退出。

使用以下关键配置：

- `encoding=False`：应用层 reader/writer 使用 `bytes`，避免 Unicode 编解码改变串口数据。
- `line_mode=False`：使用交互式逐字符终端模式。
- 不启用 TLS 和压缩。
- 使用库的默认标准协商流程处理 ECHO、SGA、BINARY、TTYPE、NAWS 等选项。

不会覆写或复制 `telnetlib3` 的 IAC/选项状态机。如果必须适配库的生命周期，只编写应用层包装器，不重新解释 Telnet 字节。

### 客户端会话

每个完成 Telnet 协商的客户端建立一个应用会话，包含：

- `telnetlib3` 提供的字节 reader/writer。
- 独立的 `TelnetInputNormalizer`，保证跨读取分块的 CRLF/CR-NUL 归一化状态不会串到其他客户端。
- 有界 `asyncio.Queue[bytes]`，用于串口广播到该客户端。
- 一个读取任务和一个发送任务。

读取任务从 Telnet reader 获取协议解析后的字节，执行回车归一化，然后调用 `on_client_data`。Telnet 协商、子协商和 IAC 命令不会进入该回调。

发送任务从会话队列取串口数据并调用 Telnet writer。IAC 转义由 `telnetlib3` 完成，桥接器不再调用自写的 `escape_outgoing()`。

### 数据流

客户端到串口：

```text
Telnet 客户端
  -> telnetlib3 协议解析/协商
  -> bytes reader
  -> TelnetInputNormalizer
  -> Controller 回调
  -> SerialWorker.write()
```

串口到客户端：

```text
SerialWorker 读取 bytes
  -> Controller
  -> TelnetServer.broadcast()
  -> 每客户端有界队列
  -> telnetlib3 writer（自动 IAC 转义）
  -> Telnet 客户端
```

## 并发、背压和故障隔离

`broadcast()` 可从串口线程或 Controller 所在线程调用。它只通过 `loop.call_soon_threadsafe()` 把广播操作投递给事件循环，不直接执行网络 I/O。

广播投递后，对每个会话使用 `put_nowait()`：

- 队列有空间时立即入队。
- 某个客户端队列已满时，只关闭该慢客户端。
- 一个客户端读取、发送或协议连接失败时，只移除该会话，其他客户端和监听服务继续运行。

客户端集合只在事件循环线程中修改，减少跨线程锁的数量。对外查询所需的监听地址和运行状态使用短临界区保护。

## 生命周期和错误处理

### 启动

`start()` 启动事件循环线程，并同步等待以下两种结果之一：

- `telnetlib3.create_server()` 成功绑定并返回实际监听地址。
- 创建失败，原始异常传播给 Controller，使现有启动回滚逻辑关闭串口。

启动等待必须有明确完成信号，不能因后台线程异常而永久阻塞。

### 停止

`stop()` 必须幂等：

1. 停止接受新连接。
2. 关闭全部客户端 writer，并取消/等待其任务。
3. 关闭 asyncio server。
4. 停止并关闭事件循环。
5. 在共享截止时间内等待后台线程退出。

停止期间的重复调用、客户端同时断开和广播投递都不得抛出未处理异常。

### 运行期错误

- 单客户端异常按会话隔离，不调用服务级 `on_error`。
- 监听器或事件循环发生使服务无法继续工作的异常时，调用现有 `on_error(message, exception)`。
- 正常客户端断开、取消任务和服务停止不记录为错误。

## 代码范围

计划修改：

- `pyproject.toml`：加入 `telnetlib3>=4.0.5,<5`。
- `requirements.txt`：加入相同运行时依赖。
- `src/serial_telnet_bridge/telnet_server.py`：改为 `telnetlib3` 的应用层适配器。
- `tests/test_telnet_server.py`：覆盖新的会话、生命周期、字节转发和故障隔离行为。
- `README.md`：说明完整 Telnet 协商、客户端兼容性及新增依赖。
- `packaging/SerialTelnetBridge.spec`：仅在 PyInstaller 自动分析不足时补充必需收集项。

计划保留：

- `src/serial_telnet_bridge/telnet_input.py`
- `tests/test_telnet_input.py`

计划删除：

- `src/serial_telnet_bridge/telnet_protocol.py`
- `tests/test_telnet_protocol.py`

删除原因是其职责已全部由 `telnetlib3` 承担；保留第二套协议解析器会造成行为分叉和维护风险。

## 测试策略

### 自动化测试

测试本项目与协议库之间的边界，不复制 `telnetlib3` 自身的 RFC 测试：

1. 启动失败能同步传播，且不会遗留事件循环线程或监听端口。
2. 新客户端能完成协商并进入客户端集合。
3. Telnet 协商和子协商字节不会进入串口回调。
4. Tab `0x09`、退格 `0x08`/`0x7F`、ANSI 方向键序列按应用数据进入串口回调。
5. CRLF 和 CR-NUL 仍归一化为单个 CR，包括跨读取分块情况。
6. 串口广播由 `telnetlib3` writer 正确发送，数据中的 IAC 不泄漏为协议命令。
7. 两个客户端相互隔离，一个断开或发送失败不影响另一个。
8. 慢客户端队列满时只关闭该客户端。
9. `stop()` 幂等，所有服务线程和任务在截止时间内退出，端口可重新绑定。
10. Controller、SerialWorker、GUI 和全部现有测试继续通过。

测试优先使用 loopback 真实 socket 或 `telnetlib3` 公共 reader/writer 接口；只在稳定制造慢发送、启动失败等边界时使用最小测试替身。

### 手工验收

连接真实板端串口，分别使用 Xshell、Windows Telnet 和 Ubuntu Telnet 验证：

- 输入字符只显示一次。
- Tab 自动补全可用。
- Backspace/Delete 行为正常，不出现 `^H` 残留。
- 上下方向键能够浏览命令历史。
- Enter 只执行一次命令。
- 多客户端都能接收板端输出。

## 打包验证

在常规测试和 ruff 通过后执行 Windows onedir 构建。确认：

- `telnetlib3`、`wcwidth` 以及 Windows 条件依赖被正确收集。
- 应用在无开发环境的目录中可以启动、监听和接受 Telnet 连接。
- 不因新增依赖重新引入已排除的大型 Qt 模块。

如果 PyInstaller 的静态分析已经完整收集依赖，则不增加 hidden imports 或整包 collect；只有构建产物实际缺模块时才做最小补充。

## 风险与控制

- `telnetlib3` 的核心 API 基于 asyncio：通过专用事件循环线程封装，避免把异步模型扩散到 Controller 和 Qt。
- Telnet 协商完成前可能有短暂连接延迟：使用库提供的协商完成机制，不自行跳过状态机；实机验证三类目标客户端的连接时间。
- Windows 依赖会增加少量打包体积：以完整协议正确性优先，并通过 onedir 构建记录实际增量。
- 串口可能包含任意 8 位数据：全程使用 `encoding=False` 和 `bytes`，并用包含 `0x00`、`0x80`、`0xFF` 的测试保护。
