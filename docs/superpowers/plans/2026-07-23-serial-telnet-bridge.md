# Serial Telnet Bridge Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` to implement this plan task-by-task. Each worker must also use `superpowers:test-driven-development`; use `superpowers:systematic-debugging` for any failure and `superpowers:verification-before-completion` before reporting completion.

**Goal:** 从空仓库交付一个可在 Windows 10/11 上运行和打包的 PySide6 桌面工具，把物理串口双向桥接为支持基础 IAC 协议的多客户端 Telnet 服务。

**Architecture:** 纯逻辑层由不可变配置模型、字节格式化函数和增量 Telnet 解析器组成；I/O 层由 `SerialWorker`、`TelnetServer` 和每客户端独立会话组成；Qt `Controller` 通过明确状态机协调启动、回滚、后台停止和统计；`MainWindow` 只收集配置、展示 signal 和保存 UI 设置。串口读取线程仅向客户端有界队列广播，客户端发送线程负责阻塞网络写，客户端接收线程解析 IAC 后才调用串口写回调。

**Tech Stack:** Python 3.11+、PySide6、pyserial、socket/threading/queue、pytest、pytest-qt、ruff、PyInstaller。

## Global Constraints

- 主运行平台为 Windows 10/11；串口和 Telnet 核心不得依赖 Windows 专属 API。
- 核心转发路径全程使用 `bytes`，不做 UTF-8 文本归一化，不补历史、不自动回显、不自动补回车。
- 仅提供 Telnet 服务；不提供裸 TCP、认证、加密、Web、数据库、自动命令或无限串口重连。
- Telnet 多客户端均可读写；不实现控制权仲裁。
- 所有阻塞 I/O 必须有超时或可通过关闭资源唤醒；正常退出不得依赖强制线程终止。
- GUI 只能在 Qt 主线程更新；工作线程只通过 Qt signal 或线程安全回调报告。
- 并行子任务不得修改同一文件；并行 worker 不执行 `git add`、`git commit` 或清理工作树，由主代理在批次验收后统一提交。
- 所有新行为先写失败测试并观察预期失败，再写最小实现。
- 项目界面和 README 使用中文；技术日志、配置键和代码标识符可使用英文。
- PyInstaller 必须使用目录模式，生成 `dist/SerialTelnetBridge/`。

---

## 1. 文件与职责锁定

```text
Serial2Telnet/
├─ .gitignore                       # Python、测试、构建、IDE 产物
├─ LICENSE                          # MIT
├─ README.md                        # 中文使用、排障、打包、限制
├─ main.py                          # 轻量源码入口
├─ pyproject.toml                   # 元数据、依赖、pytest、ruff
├─ requirements.txt                 # PySide6、pyserial
├─ requirements-dev.txt             # pytest、pytest-qt、ruff、pyinstaller
├─ assets/
│  └─ README.md                     # 后续 app.ico 说明
├─ docs/superpowers/plans/
│  └─ 2026-07-23-serial-telnet-bridge.md
├─ packaging/
│  ├─ SerialTelnetBridge.spec
│  ├─ build_windows.bat
│  └─ version_info.txt
├─ src/serial_telnet_bridge/
│  ├─ __init__.py                   # 版本号
│  ├─ __main__.py                   # python -m 入口
│  ├─ app.py                        # QApplication、高 DPI、日志、主窗口
│  ├─ controller.py                 # 状态机、启动/回滚/后台停止、统计 signal
│  ├─ formatters.py                 # 字节数、人机显示解码
│  ├─ logging_config.py             # AppDataLocation 与滚动日志
│  ├─ main_window.py                # 界面、校验、QSettings、GUI signal
│  ├─ models.py                     # 枚举、配置、校验与串口参数映射
│  ├─ resources.py                  # 源码/打包资源定位
│  ├─ serial_worker.py              # 串口生命周期、读线程、写锁
│  ├─ settings.py                   # QSettings 读写与窗口状态
│  ├─ styles.qss                    # 浅色工具界面与深色终端
│  ├─ telnet_protocol.py            # 增量 IAC 状态机与发送转义
│  └─ telnet_server.py              # 监听、会话、队列、收发线程
└─ tests/
   ├─ conftest.py                   # src 路径、Qt headless 环境、公共等待工具
   ├─ test_controller.py            # 启动/回滚/异常/幂等停止
   ├─ test_formatters.py
   ├─ test_gui_smoke.py             # 无串口、端口占用提示、主窗口关闭
   ├─ test_models.py
   ├─ test_serial_worker.py
   ├─ test_settings.py
   ├─ test_telnet_protocol.py
   └─ test_telnet_server.py         # 多客户端、慢客户端、单客户端异常、停止
```

## 2. 公共接口合同

后续任务必须使用以下名称和语义，避免并行实现后再改接口。

### 2.1 模型

```python
class ServiceState(str, Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"

@dataclass(frozen=True, slots=True)
class SerialConfig:
    port: str
    baudrate: int = 115200
    bytesize: int = 8
    stopbits: float = 1.0
    parity: str = "N"
    flow_control: str = "none"

@dataclass(frozen=True, slots=True)
class TelnetConfig:
    host: str = "127.0.0.1"
    port: int = 7000

@dataclass(frozen=True, slots=True)
class BridgeConfig:
    serial: SerialConfig
    telnet: TelnetConfig
```

- `SerialConfig.to_serial_kwargs() -> dict[str, object]` 映射 pyserial 参数；无流控时三个流控布尔值均为 `False`。
- `validate_bridge_config(config, available_ports) -> list[str]` 返回中文错误列表，不弹窗、不记录 traceback。
- `TelnetConfig.connection_command` 在 `0.0.0.0` 时返回 `telnet <本机IP> <port>`。

### 2.2 Telnet 协议

```python
@dataclass(frozen=True, slots=True)
class ParseResult:
    data: bytes
    response: bytes

class TelnetProtocolParser:
    def feed(self, chunk: bytes) -> ParseResult: ...

def escape_outgoing(data: bytes) -> bytes: ...
```

- `feed()` 保留跨分块状态。
- `DO option -> WONT option`，`WILL option -> DONT option`。
- `WONT`、`DONT` 和 `SB...IAC SE` 只过滤不回应。
- `IAC IAC` 输出一个 `0xFF`。
- 子协商内的 `IAC IAC` 仍属于子协商内容，直到真正的 `IAC SE`。

### 2.3 串口层

```python
class SerialWorker:
    def __init__(
        self,
        serial_factory: Callable[..., SerialLike] = serial.Serial,
        read_size: int = 4096,
        read_timeout: float = 0.1,
    ): ...
    def open(
        self,
        config: SerialConfig,
        on_data: Callable[[bytes], None],
        on_error: Callable[[str, BaseException], None],
    ) -> None: ...
    def write(self, data: bytes) -> int: ...
    def close(self, join_timeout: float = 2.0) -> None: ...
    @property
    def is_open(self) -> bool: ...
```

- `open()` 只在成功打开后启动非 daemon 读取线程。
- `write()` 在单一写锁内完成一次 `serial.write(data)`；空数据返回 0。
- 读或写异常只报告一次，并设置本层停止事件；Controller 负责整体停机。
- `close()` 幂等，先置事件、再关闭串口以唤醒读、最后有界 `join()`。

### 2.4 Telnet 服务层

```python
class TelnetServer:
    def __init__(
        self,
        socket_factory: Callable[..., socket.socket] = socket.socket,
        client_queue_size: int = 256,
        socket_timeout: float = 0.2,
    ): ...
    def start(
        self,
        config: TelnetConfig,
        on_client_data: Callable[[bytes], None],
        on_client_count: Callable[[int], None],
        on_error: Callable[[str, BaseException], None],
    ) -> None: ...
    def broadcast(self, serial_data: bytes) -> None: ...
    def stop(self, join_timeout: float = 2.0) -> None: ...
    @property
    def is_listening(self) -> bool: ...
    @property
    def bound_address(self) -> tuple[str, int] | None: ...
```

- 每个 `_ClientSession` 独占 socket、`TelnetProtocolParser`、有界 `queue.Queue[bytes | sentinel]`、接收线程和发送线程。
- `broadcast()` 先调用 `escape_outgoing()` 一次，再在短临界区取得会话快照；只用 `put_nowait()`。
- 队列满、单客户端 recv/send 异常只关闭该会话；通过幂等回调从集合删除并更新数量。
- 监听错误分两类：启动期 bind/listen 失败同步抛出；运行期 accept 顶层异常通过 `on_error()` 报告。
- `stop()` 幂等，顺序为停止事件、关闭监听、取快照并关闭会话、分别有界 join，不在持锁时 join。

### 2.5 Controller

```python
class BridgeController(QObject):
    state_changed = Signal(object, str)
    serial_data = Signal(bytes)
    counters_changed = Signal(int, int)
    client_count_changed = Signal(int)
    runtime_changed = Signal(str, str, str)
    error_occurred = Signal(str)
    stop_finished = Signal()

    def __init__(
        self,
        serial_worker_factory: Callable[[], SerialWorker] = SerialWorker,
        telnet_server_factory: Callable[[], TelnetServer] = TelnetServer,
    ): ...
    @Slot(object)
    def start(self, config: BridgeConfig) -> None: ...
    @Slot()
    def request_stop(self) -> None: ...
    @property
    def state(self) -> ServiceState: ...
```

- 合法转换：`STOPPED/ERROR -> STARTING -> RUNNING -> STOPPING -> STOPPED`。
- `start()` 在 GUI 线程做短启动：创建并打开串口、启动监听；若后者失败，立即关闭串口并进入 `ERROR`，资源状态等价于停止。
- 串口数据回调先累加 RX、发 `serial_data`，再 `telnet.broadcast()`。
- 客户端数据只有 `serial.write()` 成功返回后才累加 TX。
- 任意串口异常或运行期服务致命异常，通过线程安全 signal 排队请求整体停止；错误信息在本次停止后仍可显示。
- `request_stop()` 只改变状态和启动一个清理线程，不在 GUI 线程执行阻塞 join。
- 清理线程结束后通过内部 signal 回到主线程完成状态切换。

### 2.6 GUI 与设置

- `MainWindow` 构造函数允许注入 `controller`、`settings_store` 和串口枚举函数，便于无硬件测试。
- `AppSettings` 负责稳定键名：`serial/*`、`telnet/*`、`ui/auto_scroll`、`window/geometry`。
- 终端控件使用 `QPlainTextEdit`，`document().setMaximumBlockCount(50_000)`。
- 终端显示执行 UTF-8 `errors="replace"` 增量解码，保留被拆分的多字节字符状态；关闭服务不清空终端。
- 主窗口关闭时保存设置；若服务运行，忽略首次 close event，请求停止，收到 `stop_finished` 后再次关闭。

---

## 3. 依赖图与并行批次

```mermaid
flowchart TD
    T0["T0 仓库骨架与公共模型"]
    T1["T1 Telnet 协议"]
    T2["T2 格式化、设置与资源"]
    T3["T3 SerialWorker"]
    T4["T4 TelnetServer"]
    T5["T5 Controller 生命周期"]
    T6["T6 日志系统"]
    T7["T7 MainWindow 与 app"]
    T8["T8 集成与 GUI 场景测试"]
    T9["T9 README 与 Windows 打包"]
    T10["T10 全量验收"]

    T0 --> T1
    T0 --> T2
    T0 --> T3
    T0 --> T6
    T1 --> T4
    T3 --> T5
    T4 --> T5
    T2 --> T7
    T5 --> T7
    T6 --> T7
    T5 --> T8
    T7 --> T8
    T7 --> T9
    T8 --> T10
    T9 --> T10
```

### 推荐调度

| 批次 | 可并行任务 | 前置条件 | 批次门禁 |
|---|---|---|---|
| A | T0（单独执行） | 无 | 模型测试、安装导入、ruff |
| B | T1、T2、T3、T6（最多四个 worker） | T0 已验收 | 四个任务各自定向测试；主代理再跑全部已有测试 |
| C | T4（单独） | T1 已验收 | 协议 + server 测试通过 |
| D | T5（单独） | T3、T4 已验收 | controller、serial、server 测试通过 |
| E | T7、T9 的文档初稿可并行 | T2、T5、T6 已验收；T9 不得先定测试结果 | GUI smoke 与资源定位通过 |
| F | T8（单独） | T7 已验收 | 集成场景通过 |
| G | T9 打包收尾、T10 全量验收 | 全部实现已验收 | pytest、ruff、源码 GUI、PyInstaller、打包 exe |

### 并行安全规则

1. 每个 worker 仅改自己任务列出的文件。
2. `pyproject.toml`、`README.md`、`main_window.py`、`controller.py` 属于单写者文件。
3. 并行 worker 不暂存、不提交、不格式化全仓库。
4. 主代理在每批结束后检查 `git diff --check`、运行批次门禁，再按批次提交。
5. 如果公共接口需要变化，worker 先报告，不直接跨任务改调用方；由主代理更新合同并顺序修复。

---

## 4. 子任务明细

### T0：仓库骨架、项目配置与公共模型

**负责文件**

- 创建：`.gitignore`
- 创建：`pyproject.toml`
- 创建：`requirements.txt`
- 创建：`requirements-dev.txt`
- 创建：`main.py`
- 创建：`src/serial_telnet_bridge/__init__.py`
- 创建：`src/serial_telnet_bridge/__main__.py`
- 创建：`src/serial_telnet_bridge/models.py`
- 创建：`tests/conftest.py`
- 创建：`tests/test_models.py`

**依赖：** 无。

**产出：** 可安装的 src-layout 包、版本号、配置模型、串口参数映射、配置校验。

**步骤**

- [ ] 写 `test_models.py`，覆盖默认 115200/8N1、五种校验、三种停止位、四种数据位、四种流控映射、三个无流控参数均为 `False`、空串口、不存在串口、无效波特率、空/不可解析地址、端口边界与 `0.0.0.0` 连接命令。
- [ ] 运行 `python -m pytest tests/test_models.py -q`，确认因包或类型尚不存在而失败。
- [ ] 创建 package 骨架和 `models.py` 最小实现；地址校验使用 `socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)`，把异常转换成中文验证结果。
- [ ] 配置 pytest 的 `testpaths = ["tests"]`、`addopts = "-ra"`；ruff 目标 `py311`，行宽 100，启用 `E/F/I/UP/B/SIM`。
- [ ] 运行 `python -m pytest tests/test_models.py -q`，预期全部通过。
- [ ] 运行 `python -m ruff check src tests main.py` 和 `git diff --check`。

**验收**

- `python main.py` 此时允许只报“GUI 尚未实现”的清晰导入错误，但包导入和模型测试必须通过。
- 项目元数据名称为 `serial-telnet-bridge`，Python 要求 `>=3.11`。

### T1：增量 Telnet IAC 协议

**负责文件**

- 创建：`src/serial_telnet_bridge/telnet_protocol.py`
- 创建：`tests/test_telnet_protocol.py`

**依赖：** T0。

**产出：** 纯逻辑、无 socket 依赖、可跨任意 `recv()` 分块解析的状态机。

**步骤**

- [ ] 先写参数化失败测试，覆盖规格要求的 13 项：ASCII、任意二进制、DO/WILL 拒绝、WONT/DONT 过滤、IAC IAC、SB 过滤、拆分命令、混合数据、发送转义、连续命令、不完整命令、实例隔离。
- [ ] 补充边界失败测试：`IAC` 与命令字分别拆分；`SB` 内出现 `IAC IAC`；`SB` 的 `IAC` 与 `SE` 拆分；空 feed；连续 feed 后普通数据恢复。
- [ ] 运行 `python -m pytest tests/test_telnet_protocol.py -q`，确认因实现缺失而失败。
- [ ] 用枚举状态实现 `DATA/IAC/NEGOTIATION/SUBNEGOTIATION/SUBNEGOTIATION_IAC`；不得用正则或一次性替换。
- [ ] 运行定向测试，确认全部通过。
- [ ] 运行 `python -m ruff check src/serial_telnet_bridge/telnet_protocol.py tests/test_telnet_protocol.py`。

**验收**

- 输入 `b"\xff"` 后再输入 `b"\xfd\x01abc"`，第二次结果只含 `data=b"abc"`、`response=b"\xff\xfc\x01"`。
- `escape_outgoing(b"a\xffb") == b"a\xff\xffb"`。

### T2：格式化、QSettings 与资源定位

**负责文件**

- 创建：`src/serial_telnet_bridge/formatters.py`
- 创建：`src/serial_telnet_bridge/settings.py`
- 创建：`src/serial_telnet_bridge/resources.py`
- 创建：`tests/test_formatters.py`
- 创建：`tests/test_settings.py`

**依赖：** T0。

**产出：** 人类可读字节数、增量显示解码器、稳定设置键与源码/打包资源路径。

**步骤**

- [ ] 写失败测试验证 `0 B`、`999 B`、`1.0 KB`、`1.5 MB`、负数拒绝，以及 UTF-8 多字节跨 chunk、不合法字节替换。
- [ ] 写失败测试验证 QSettings 临时 INI 中配置 round-trip、默认值、布尔值解析、窗口 geometry 字节保存，以及缺失样式资源给出 `FileNotFoundError`。
- [ ] 运行两个测试文件，确认预期失败。
- [ ] 实现 `format_byte_count()`、`TerminalDecoder.feed()/flush()`、`AppSettings.load_bridge_values()/save_bridge_values()`、`load_ui_values()/save_ui_values()` 和 `resource_path()`。
- [ ] 资源定位优先 `sys._MEIPASS`，否则使用当前包目录；不得依赖当前工作目录。
- [ ] 运行定向测试与 ruff。

**验收**

- 格式化采用 1024 进制；B 不显示小数，KB 及以上显示一位小数。
- settings 层只存普通值，不持有 MainWindow 或 Controller。

### T3：SerialWorker 与可注入假串口

**负责文件**

- 创建：`src/serial_telnet_bridge/serial_worker.py`
- 创建：`tests/test_serial_worker.py`

**依赖：** T0。

**产出：** 可打开、块读取、锁定写、异常报告、自然停止的串口工作类。

**步骤**

- [ ] 在测试中实现线程安全 `FakeSerial`，其 `read()` 由 `queue.Queue` 驱动、支持注入异常、记录构造参数和写调用，并在 close 后唤醒 read。
- [ ] 写失败测试：打开参数正确；读取无换行字节块；并发写每次调用不交错；空写；打开失败不留线程；读异常只报告一次；写异常报告；重复 close；close 后线程退出。
- [ ] 运行 `python -m pytest tests/test_serial_worker.py -q`，确认预期失败。
- [ ] 实现单一生命周期锁、独立写锁和 stop event；回调在锁外执行。
- [ ] 读取循环捕获 `serial.SerialException`、`OSError`；线程顶层额外捕获 `Exception` 并 `logger.exception()`。
- [ ] 运行定向测试；使用条件轮询而不是固定长 sleep 验证线程退出。
- [ ] 运行 ruff。

**验收**

- 读取必须调用 `read(4096)`，超时默认 `0.1` 秒，不得调用 `readline()`。
- `close()` 可从未打开、正在运行、异常后任意状态重复调用。

### T4：TelnetServer、客户端独立解析器和背压

**负责文件**

- 创建：`src/serial_telnet_bridge/telnet_server.py`
- 创建：`tests/test_telnet_server.py`

**依赖：** T1；仅消费 T0 的 `TelnetConfig`。

**产出：** 真正的 Telnet 多客户端服务器，支持会话隔离、有界发送队列和单客户端故障隔离。

**步骤**

- [ ] 先用 loopback 真实 socket 编写失败测试，不模拟协议本身：服务绑定 `127.0.0.1:0`、连接两个客户端、两者收到广播、IAC 正确转义、协商不进入写回调、输入原样写回调、断开一个后另一个继续工作。
- [ ] 加入可控 fake socket/会话级测试：发送失败只移除该客户端；接收失败只移除该客户端；小队列满断开慢客户端；重复 stop；accept/recv/send 线程在 stop 后退出。
- [ ] 运行 `python -m pytest tests/test_telnet_server.py -q`，确认预期失败。
- [ ] 实现 `_ClientSession`，其 `close()` 必须幂等；关闭 socket 使用 `shutdown()` 失败可忽略，再 `close()`；sentinel 用私有唯一对象。
- [ ] 实现 `TelnetServer`；监听 socket 设置 `SO_REUSEADDR` 和短 timeout；启动期 bind/listen 异常原样抛给 Controller 包装。
- [ ] 广播只做 `escape_outgoing + 会话快照 + put_nowait`，不得 `sendall()`。
- [ ] 运行协议与 server 定向测试至少 20 次循环，捕捉竞态：`1..20 | ForEach-Object { python -m pytest tests/test_telnet_server.py -q }`。
- [ ] 运行 ruff。

**验收**

- 每个客户端有两个明确命名的工作线程，stop 后均不可存活。
- 客户端集合锁内不得执行 socket I/O 或 join。
- `port=0` 仅允许测试使用；GUI 校验仍限制为 1～65535。

### T5：BridgeController 状态机与完整生命周期

**负责文件**

- 创建：`src/serial_telnet_bridge/controller.py`
- 创建：`tests/test_controller.py`

**依赖：** T3、T4。

**产出：** 唯一服务状态源、顺序启动、失败回滚、后台停止、串口异常整体停机、RX/TX 统计。

**步骤**

- [ ] 创建 fake serial worker 和 fake Telnet server，记录严格调用顺序和可注入异常。
- [ ] 写失败测试：成功顺序为 serial open 后 telnet start；监听失败回滚串口；串口打开失败不启动监听；重复 start 被拒绝；重复 stop 不报错；停止顺序为 telnet 后 serial；清理在线程中执行；异常触发整体停止；新一轮启动计数清零。
- [ ] 写统计失败测试：串口读取按原始 bytes 增 RX；只有串口 `write()` 返回长度才增 TX；Telnet 协商没有进入 controller 回调因而不计 TX；GUI 清空不影响计数。
- [ ] 使用 `pytest-qt` 的 `qtbot.waitSignal()`/`waitUntil()` 验证信号在主线程可安全消费。
- [ ] 运行 `python -m pytest tests/test_controller.py -q`，确认预期失败。
- [ ] 实现锁保护状态机；Qt signal 只传不可变值；清理线程不得直接改 QObject/UI。
- [ ] 对 bind 失败生成 `无法监听 <host>:<port>，端口可能已被占用。`；完整 traceback 只进 logging。
- [ ] 运行 controller、serial、server 全套测试与 ruff。

**验收**

- 任何启动失败后 `serial_worker.is_open == False` 且 `telnet_server.is_listening == False`。
- 停止按钮调用在很短时间内返回；资源 join 在后台完成。
- 所有状态转换均由一个 `ServiceState` 字段表达。

### T6：应用日志与日志目录

**负责文件**

- 创建：`src/serial_telnet_bridge/logging_config.py`
- 创建：`tests/test_logging_config.py`

**依赖：** T0。

**产出：** `QStandardPaths.AppDataLocation/logs` 下的滚动应用日志。

**步骤**

- [ ] 写失败测试：自定义临时 base dir 时创建 `logs`；RotatingFileHandler 的 `maxBytes` 和 `backupCount` 合理；重复配置不叠加 handler；异常 traceback 写入文件；日志中不记录客户端 payload。
- [ ] 运行定向测试确认失败。
- [ ] 实现 `configure_logging(base_dir: Path | None = None) -> Path`，返回日志目录；默认单文件 2 MB、3 个备份、UTF-8。
- [ ] 约定事件日志只记录连接地址、字节计数、状态和异常，不记录完整用户输入。
- [ ] 运行定向测试和 ruff。

**验收**

- 日志初始化失败时应用仍可启动，回退到 `NullHandler` 或 stderr（源码模式），不得导致 GUI 崩溃。

### T7：MainWindow、QSS 和应用入口

**负责文件**

- 创建：`src/serial_telnet_bridge/main_window.py`
- 创建：`src/serial_telnet_bridge/app.py`
- 创建：`src/serial_telnet_bridge/styles.qss`
- 修改：`main.py`
- 修改：`src/serial_telnet_bridge/__main__.py`
- 创建：`tests/test_gui_smoke.py` 的基础部分

**依赖：** T2、T5、T6。

**产出：** 完整中文 Windows 桌面界面、配置恢复、串口枚举、终端限制和按钮行为。

**步骤**

- [ ] 先写 GUI 失败测试：无串口启动主窗口不崩溃；默认字段正确；刷新保留不存在的旧端口并提示不可用；运行态禁用配置；自动滚动；清空不改计数；复制命令；保存 UTF-8；close 触发异步 stop。
- [ ] 设置测试环境 `QT_QPA_PLATFORM=offscreen`，运行 GUI 测试确认因窗口缺失而失败。
- [ ] 建立 1100×700 左右布局，最小尺寸约 900×560；左侧串口/Telnet 分组和主按钮，右侧工具栏及 `QPlainTextEdit`，底部状态栏。
- [ ] 串口列表使用 `serial.tools.list_ports.comports()`；显示设备名与说明，保存值只用设备名。
- [ ] 字体按 Cascadia Mono、Consolas、`QFontDatabase.systemFont(FixedFont)` 顺序选择。
- [ ] 实现状态颜色和按钮防重入；运行态禁用所有不可改控件，停止完成恢复。
- [ ] 使用 `QFileDialog` 保存当前文本；用 `QDesktopServices.openUrl(QUrl.fromLocalFile(...))` 打开日志目录；使用剪贴板复制命令。
- [ ] 使用增量 `TerminalDecoder` 更新显示；maximumBlockCount 为 50,000；自动滚动关闭时保持当前位置，重新开启立即到底。
- [ ] 在 `app.py` 设置组织/应用名、Fusion 样式、QSS、高 DPI 兼容属性，然后构造 controller 和窗口。
- [ ] 运行 GUI、controller、settings 测试和 ruff。

**验收**

- `python main.py` 与 `python -m serial_telnet_bridge` 均可打开同一主窗口。
- GUI 不直接导入 `socket`，不执行串口 read/write，不持有客户端会话。
- 没有串口时启动按钮校验给出中文提示，应用保持可操作。

### T8：集成场景与异常收口

**负责文件**

- 扩展：`tests/test_gui_smoke.py`
- 扩展：`tests/test_controller.py`
- 扩展：`tests/test_telnet_server.py`
- 必要时修改：`src/serial_telnet_bridge/controller.py`、`main_window.py`、`telnet_server.py`，但每个修复必须先有失败回归测试

**依赖：** T5、T7。

**产出：** 完成标准中的无硬件、端口占用、异常停机、线程退出场景。

**步骤**

- [ ] 写真实 loopback 集成测试：预占端口后启动 Controller，断言中文占用提示、串口被关闭、状态为 `ERROR`。
- [ ] 写 fake serial 集成测试：运行中注入拔出异常，等待状态进入 `STOPPED`，Telnet 端口可重新 bind。
- [ ] 写两个真实客户端集成测试：实时广播、一个断开、另一个继续；停止后两个 socket 都关闭且端口可重新使用。
- [ ] 写主窗口关闭测试：运行时 close 不冻结，清理完成后窗口关闭。
- [ ] 写不存在串口配置恢复测试：下拉框保留旧值、标注不可用、不自动启动。
- [ ] 逐项运行并观察失败；只修复已复现的根因。
- [ ] 连续执行完整 pytest 10 次，确认无间歇性线程竞态。
- [ ] 检查测试进程结束后无名为 `SerialReader`、`TelnetAccept`、`TelnetClientRecv-*`、`TelnetClientSend-*`、`BridgeStop` 的活动线程。

**验收**

- 启动失败回滚、重复停止、串口异常、单客户端异常和停止线程退出均有自动化证据。
- 测试不要求真实串口或开发板。

### T9：README、许可证、资源说明和 Windows 目录打包

**负责文件**

- 创建：`README.md`
- 创建：`LICENSE`
- 创建：`assets/README.md`
- 创建：`packaging/SerialTelnetBridge.spec`
- 创建：`packaging/build_windows.bat`
- 创建：`packaging/version_info.txt`

**依赖：** 文档初稿可在 T7 后开始；打包结果只能在 T10 后填写。

**产出：** 可开源发布的中文文档和不依赖开发机绝对路径的 PyInstaller 配置。

**步骤**

- [ ] README 完整覆盖：用途、功能、界面、环境、venv、依赖、两种运行方式、测试、Telnet 连接、防火墙、127.0.0.1 与 0.0.0.0、串口占用、IAC/“?”、目录打包、日志路径、已知限制、真实板验收 10 步。
- [ ] `assets/README.md` 说明把 `app.ico` 放入 assets 后如何在 spec 的 `icon=` 中启用；当前默认图标不阻塞构建。
- [ ] spec 通过 `Path(SPECPATH).parent.parent` 解析根目录，收集包内 `styles.qss`，使用 `collect_all("PySide6")` 或经过验证的 hooks，`console=False`，`name="SerialTelnetBridge"`，COLLECT 目录模式。
- [ ] version info 使用合法 PyInstaller Windows 版本资源，产品名和文件描述一致。
- [ ] batch 脚本切根目录、检查 `python`、安装 requirements 两份、只删除已验证的项目根 `build`/`dist`、执行 `python -m PyInstaller --noconfirm --clean packaging\SerialTelnetBridge.spec`、检查 exe 存在、错误码非零、始终 `pause`。
- [ ] 运行 `python -m ruff check .`；README 命令与真实项目配置逐项核对。

**验收**

- spec、batch 和代码均无用户目录、虚拟环境或 Python 安装绝对路径。
- 打包模式明确为 onedir，不出现 `--onefile`。

### T10：Windows 全量验收与发布前报告

**负责文件**

- 原则上不新增功能文件；失败时回到对应任务先写回归测试。
- 允许更新：`README.md` 中已验证结果或已知限制。

**依赖：** T0～T9 全部通过。

**步骤**

- [ ] 创建并激活 Python 3.11+ 虚拟环境：`py -3.11 -m venv .venv`、`.venv\Scripts\python -m pip install -U pip`。
- [ ] 安装：`.venv\Scripts\python -m pip install -r requirements.txt -r requirements-dev.txt`。
- [ ] 运行全量测试：`.venv\Scripts\python -m pytest -q`，记录通过数、耗时、零失败。
- [ ] 运行静态检查：`.venv\Scripts\python -m ruff check .`，要求 exit 0。
- [ ] 运行格式检查：`.venv\Scripts\python -m ruff format --check .`；若失败先格式化，再重新执行 pytest 和 ruff check。
- [ ] 源码 GUI smoke：启动 `python main.py`，按窗口可见条件轮询，截图或记录进程/窗口证据后正常关闭。
- [ ] 无串口 smoke：在无真实设备或注入空枚举时打开窗口，确认不崩溃且启动校验可读。
- [ ] 端口占用 smoke：预占 `127.0.0.1:7000` 后尝试启动，确认中文提示且串口 fake/测试端被释放。
- [ ] 执行打包：`.venv\Scripts\python -m PyInstaller --noconfirm --clean packaging\SerialTelnetBridge.spec`。
- [ ] 确认 `dist\SerialTelnetBridge\SerialTelnetBridge.exe` 与 Qt/PySide6 运行库、`styles.qss` 存在。
- [ ] 启动打包 exe，等待主窗口可见；正常关闭，确认无残留进程和监听端口。
- [ ] 运行 `git diff --check`、`git status --short`，确认没有意外缓存、构建目录或敏感文件被跟踪。
- [ ] 对照原始规格逐条核验，最终报告只陈述本轮有实际命令输出支持的结果。

**最终验收证据格式**

```text
Environment: Windows <version>, Python <version>
pytest: <N> passed in <seconds>, exit 0
ruff check: All checks passed, exit 0
ruff format --check: <N> files already formatted, exit 0
source GUI: window visible, graceful close confirmed
no-serial: Chinese validation shown, no crash
port-in-use: friendly error shown, rollback confirmed
PyInstaller: exit 0
artifact: dist/SerialTelnetBridge/SerialTelnetBridge.exe exists
packaged GUI: window visible, graceful close confirmed
limitations: real-board validation pending or completed with exact observations
```

---

## 5. 主代理集成检查清单

每个子代理完成后，主代理必须执行以下检查，不能只采信子代理的完成声明。

- [ ] 查看该任务实际 diff，确认只改负责文件。
- [ ] 核对测试确实先失败于缺失行为，而非测试拼写或环境错误。
- [ ] 运行该任务定向测试。
- [ ] 运行所有已存在测试，防止接口漂移。
- [ ] 运行该任务涉及文件的 ruff。
- [ ] 检查线程、socket、串口清理路径和错误日志。
- [ ] 检查是否引入超范围功能：历史补发、控制权、裸 TCP、认证、自动命令、无限重连、asyncio。
- [ ] 批次结束后由主代理统一提交，提交信息说明任务范围和验证结果。

## 6. 计划自检结果

- **规格覆盖：** 18 个原始章节均映射到 T0～T10；协议 13 项在 T1，生命周期 5 项和线程退出在 T3～T8，GUI/QSettings/日志在 T2/T6/T7，Windows 打包与 exe smoke 在 T9/T10。
- **并行冲突：** 批次 B 的四个任务文件完全分离；后续对公共集成文件采用单写者和顺序批次。
- **关键歧义决策：** 使用 `QPlainTextEdit`；GUI 采用增量 UTF-8 replacement decoder；Controller 启动同步但停止异步；启动期 bind 错误同步回滚；测试允许端口 0 而 GUI 不允许；日志不永久记录原始串口流。
- **风险最高区域：** 客户端会话幂等清理、后台 stop 与 Qt 主线程交接、PyInstaller Qt 收集。三者分别由 T4、T5/T8、T9/T10 设置独立门禁。
- **占位符检查：** 没有未决占位项；所有任务均有负责文件、依赖、测试命令和验收条件。
