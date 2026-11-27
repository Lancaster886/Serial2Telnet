# 串口 MCP 使用说明

现提供 6 个串口工具及 3 个文件传输工具。`file_probe`、`file_transfer`、`file_cleanup` 见 [文件传输说明](file-transfer.md)。

## 连接与共享模型

桌面程序默认提供 `http://127.0.0.1:8765/mcp`，使用 MCP Streamable HTTP，支持标准初始化、工具发现和结构化工具结果。客户端应使用 HTTP MCP 连接方式，不是 SSE-only 或 stdio 配置。

主窗口右上角的 **MCP 服务** 打开全局设置弹窗，可编辑监听 IPv4 地址、端口、Token 认证及自动启动选项。

- 默认地址 `127.0.0.1`，也可以监听 `0.0.0.0` 或指定本机 IPv4。
- “保存配置”仅保存；“保存并启动 / 保存并重启”立即应用。已保存配置与运行配置不同时，弹窗明确提示。
- 启停在后台执行。停止或重启 MCP 会取消已有 AI 会话、使旧 session_id 失效，但保留串口、Telnet 和 RX 历史。服务再次启动后需要重新 attach。
- 监听 `0.0.0.0` 时复制的是本机 URL；局域网客户端应将 `127.0.0.1` 换成本机实际 IP。
- 启用 Token 后，请在 MCP 客户端配置请求头 `Authorization: Bearer <token>`。所有 HTTP 请求都检查 Token，错误或缺失返回 401。更换 Token 后须重启 MCP 应用。
- Token 输入默认隐藏，支持随机生成和复制。Token 存储于当前用户的 QSettings（Windows 通常为注册表），不是加密凭据库；不会出现在连接 URL 中。
- `--mcp-port 8766` 覆盖本次启动端口，`--no-mcp` 跳过本次自动启动；仍可从界面手动启动。界面保存会写入当前表单配置。

GUI、Telnet、MCP 使用同一个 `SerialWorker`。MCP 不独占打开第二个串口，也不解析 Telnet 协商。用户先在 GUI 启动桥接，然后明确告诉 AI 使用哪个 COM 口。没有设备别名、稳定身份推断或自动跨 COM 重连。

每次桥接启动产生独立的连接代次。停止、拔线或通信错误会唤醒等待并返回断线。即使之后同一个 COM 再次启动，旧 AI 会话也不能操作新连接，必须再次 attach。

人类通过 Telnet 观察，AI 结束操作后人类再输入。没有人机写入仲裁。同一 COM 的多个 AI 发送/执行调用不允许重叠，冲突立即返回 busy，不会悄悄排队执行。

## 工具

### `serial_list()`

返回系统枚举的 COM 口以及程序已运行过的桥接状态，包括串口参数、Telnet 监听端点、历史位置和最后接收时间。COM 是否可操作以桥接 `state=running` 为准。

### `serial_attach(port, encoding="utf-8", newline="cr")`

加入已经运行的 COM 桥接，返回 `session_id`。大小写不敏感，不自动打开或配置串口。

- 编码：`utf-8`、`ascii`、`latin-1`、`gbk`、`gb18030`。
- 行尾：`none`、`cr`、`lf`、`crlf`。
- 新会话的读取游标位于当时的 RX 末尾。查看之前的输出使用 `tail_lines` 或明确的历史游标。
- 编码和行尾仅作用于该 AI 会话，不改变 Telnet 行尾归一化规则。

### `serial_execute(session_id, command, expect=null, timeout_ms=10000, idle_ms=300, max_bytes=16384, newline=null, execution_mode="raw", clean=false)`

记录 RX 末尾位置，发送一次命令，然后收集新输出：

- 有 `expect`：等待正则表达式命中，或达到总等待时间。
- 没有 `expect`：收到新数据之后，等待 `idle_ms` 静默。始终没收到新数据则超时。
- `newline=null` 使用 attach 设置的行尾；不要同时在 command 内手写相同行尾。
- 匹配可以跨接收块，提示符不必带换行。匹配范围为仍保留的本次 RX，不受返回大小限制。
- 正则针对解码后的原始终端文本，不自动移除 ANSI；可用 `(?m)` 开启多行锚点。
- 回显、异步日志也属于 RX。选择完整、输出特有的匹配条件，避免把命令回显当成结果。
- 默认 raw 模式不查询 shell 退出码，`exit_code=null`。确认目标为 POSIX shell 后可显式使用下述 posix 模式。
- 不自动重试命令，尤其是超时、部分写入或断线时。

`timeout_ms` 范围 0–120000；串口写入另有 2 秒写超时。`max_bytes` 范围 4–65536，按原始字节计数。超时仍返回捕获的部分输出。

### `serial_read(session_id, cursor=null, tail_lines=null, wait_for=null, timeout_ms=0, max_bytes=16384, mode="text", clean=false, command_id=null)`

- 默认读取并推进本会话游标；不同会话互不消费对方的数据。
- 指定 `cursor` 可重读，返回的 `next_cursor` 可用于分页。
- `tail_lines` 为 1–10000，只查看最近 N 行，不改变增量游标；不能与 cursor 或 wait_for 混用。
- `wait_for` 正则等待从选定游标开始的输出，历史数据也参与匹配。要仅等待新数据，显式传入已知 RX 末尾位置。
- 无匹配条件且 timeout 大于零时，等待首次可用字节。
- `mode="hex"` 返回原始字节的十六进制表示。文本模式保留末尾不完整字符，留给下一次读取，不因为接收分块而损坏 UTF-8。

每个桥接保留 1 MiB 有界 RX 字节缓冲，不需要 AI 持续轮询。不是永久磁盘抓包；界面清屏不清除此历史。

## 实机交互优化

### 明确获取 shell 退出码

已确认是 Linux / POSIX shell 时，可以使用：

```json
{
  "session_id": "…",
  "command": "uname -a; false",
  "execution_mode": "posix",
  "expect": "(?m)^\\[root@Ingenic-uc1_1:[^\\r\\n]*\\]# ?",
  "clean": true,
  "timeout_ms": 5000
}
```

工具在子 shell 中执行命令，并输出随机结束标记及 `$?`。完整标记不会连续出现在发送文本中，避免命令回显被当成完成。返回 `exit_code=1`、`command_completed=true`；若同时指定 expect，仅在结束标记之后匹配提示符，成功时 `prompt_matched=true`。

- 不提供 expect 时，结束标记出现即可返回 `completion_reason=shell_exit`，不保证提示符已完整到达。
- 等待提示符超时但已收到结束标记时，仍返回已知的 exit_code，明确区分“命令已结束”和“提示符已就绪”。
- 仅支持不含 CR/LF/NUL 的一行 shell 代码；一行内可以组合命令。不适用于 U-Boot、AT 或交互式登录。
- 使用子 shell，`cd`、变量赋值等不影响外层终端；需要保持终端状态时用 raw 模式。
- 返回码表示整段 shell 代码的最终状态，不代表其中每条命令都成功。中途断线或 Ctrl-C 可能使结束标记缺失，此时不猜测返回码。

### 超时后继续跟踪，不重发

posix 执行返回 `command_id`。若超时，后续调用：

```json
{"session_id":"…","command_id":"返回的 command_id","timeout_ms":5000}
```

通过 `serial_read` 继续等待同一命令结束。可附带 `wait_for` 在结束标记后匹配提示符，即使标记或提示符跨两次读取也能识别。只保留本会话最新一次 posix 命令记录；输出本身仍从当前游标分页。历史被覆盖时照常报告 dropped_bytes，缺失的结束标记无法恢复。

### 可读文本视图

execute / read 的 `clean=true` 会额外返回 `clean_output`：过滤 ANSI CSI/OSC 和控制字符，将 CR、CRLF、CRCRLF 规范化为 LF。分页时会使用保留的前文恢复过滤状态，避免跨页 ANSI 片段泄漏。

原始 `output`、历史字节和游标完全保留；仍可用 hex 获取原始数据。该视图不是完整终端模拟器，不猜测删除命令回显、不拼接可能合法的换行、不还原光标移动覆盖。历史覆盖后，已经丢失的控制序列上下文也无法恢复。

### `serial_send(session_id, data, mode="text", newline="none", wait_for=null, timeout_ms=10000, trigger_command=null)`

直接发送，不自动等待设备确认。默认不追加换行：

```json
{"session_id":"…","mode":"hex","data":"03"}
```

以上发送 Ctrl-C 字符；它不是串口 BREAK。hex 模式不能追加文本行尾。

提供 `wait_for` 时，先记录 RX 末尾，只匹配之后的新输出，命中后立即发送 data。等待超时不会发送回复。

可同时提供 `trigger_command`：先记录位置，再发送该命令（使用 attach 行尾），等待提示出现后立即发送 data。例如：

```json
{
  "session_id": "…",
  "trigger_command": "reboot",
  "wait_for": "Hit any key to stop autoboot",
  "data": " ",
  "newline": "none",
  "timeout_ms": 30000
}
```

记录位置在触发命令之前，即使设备立即回复也不会错过。超时只表示未发送后续回复，**触发命令可能已执行**；`trigger_bytes_written` 单独报告触发命令写入量。该功能是单步触发/响应，不是任意脚本执行器。

### `serial_detach(session_id)`

取消此会话等待中的动作，阻止后续写入，并等待已经开始的串口写调用退出。成功返回 `detached=true` 后，此会话不再发送。重复 detach 是幂等操作。

桥接、Telnet 和 RX 历史继续运行；不会隐式发送 Ctrl-C，设备程序可能仍在运行。如果需要中断设备程序，应先发送 Ctrl-C 并观察结果，然后 detach。

AI 打开了多个会话时，需要结束所有会话后再告诉用户“我已停止操作，你可以输入”。正在等待的工具调用可由另一个 MCP 调用 detach 取消；客户端若不支持并发工具调用，可使用较短 timeout。

## 如何解释结果

| 字段 | 含义 |
| --- | --- |
| `completion_reason=matched` | 命中所给正则，不等于业务成功 |
| `completion_reason=shell_exit` | posix 模式已取得退出码，提示符可能尚未到达 |
| `completion_reason=idle` | 收到新数据后暂时静默，不等于命令结束 |
| `completion_reason=timeout` | 等待期限到；不要自动重发 |
| `completion_reason=available` | 返回当前可用历史 |
| `completion_reason=cancelled` | 会话结束或 MCP 请求被取消 |
| `completion_reason=disconnected` | 原连接停止或断开 |
| `completion_reason=pattern_timeout` | 正则单次匹配超过计算时间限制 |
| `completion_reason=sent` | 主机写调用完成，不是设备应答 |
| `completion_reason=partial_write` | 只写入部分字节，禁止盲目重试 |
| `completion_reason=write_error` | 写调用异常；已发送多少可能未知 |
| `truncated` | 本次返回达到上限；可以继续读取剩余历史 |
| `dropped_bytes` | 所请求的历史已被环形缓冲覆盖的字节数 |
| `next_cursor` | 本次输出之后的字节位置 |
| `observed_end_cursor` | 返回快照时整个 RX 流的末尾 |
| `pending` | 快照中还有字节未返回，不表示未来不会再有输出 |
| `last_rx_at` | 最近一次 RX 的 Unix 时间（秒），不是每行时间戳 |

匹配成功时输出也可能被截断，匹配到的内容可能在下一页；用 `next_cursor` 继续读取。数据被覆盖时不会伪造完整日志。

## 建议给 AI 的操作约定

> 设备在 COM3。先 serial_list，再 serial_attach 到 COM3，使用 serial_read 查看最近输出。发送命令优先用 serial_execute，并根据实际设备提示符设置 expect。超时先检查已有输出，不自动重发。完成后 serial_detach，确认后明确告诉我你已停止操作。

## 验证

自动化测试涵盖独立游标、字节溢出与分页、分块文本、即时回复、旧提示符隔离、条件触发发送、断开与重启隔离、并发命令拒绝、detach 与在途写入、真实 HTTP MCP 初始化/发现/调用及并发取消。

真实设备验收：启动 COM 桥接并连接 Telnet；AI attach 后发送板端已知命令，确认两个入口看到同一输出；等待超时确认无重复命令；detach 后人工输入；拔插后确认旧会话无法写入，人工确认 COM 并重启桥接后重新 attach。
