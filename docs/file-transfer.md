# 文件传输

本项目不提供 WebDAV 服务或账号。使用者需自行搭建并配置自己的主、备用服务，
服务应支持 PUT、GET、DELETE 和 Basic 认证，并能从主机和板端访问。
发布包不包含预配置的 DAV 地址、账号或密码。

主窗口右上角 **文件传输** 配置主、备用 WebDAV 的地址、用户名和密码。
凭据保存在当前 Windows 用户的应用设置中，不随源码分发；修改后下一次传输生效。

## 自动选择

1. 电脑向主服务上传随机小文件，板端尝试下载并核验；失败则尝试备用。
2. 电脑侧两个服务均无法使用，返回 `webdav_unavailable`，附带各次尝试结果。
3. 电脑侧 WebDAV 可用，但板端无法访问时，进入串口分支。这不代表已经确定整个互联网断网。
4. 探测 `rx/sx`，以及支持 `-X` 的 `rz/sz/rb/sb`，使用 XMODEM；没有对应工具时使用 Base64 分块。
5. 若检测到串口工具但不支持本版适配的 XMODEM，返回 `serial_protocol_not_supported`。

数据传输阶段的确定失败也会尝试备用服务；板端命令超时或结果不确定时停止，不重发。
板端下载支持 curl / wget；上传支持 curl，或 HTTP 地址下的 nc + FIFO。
兼容旧 BusyBox 的 wget、nc 和 mknod；长命令拆成短行写入临时脚本，避免终端行长度限制。
Base64 不要求 stty。始终使用原有物理串口，保留 Telnet 观察连接。

## MCP 工具

### `file_probe(session_id)`

在已确认的 POSIX shell 探测工具，返回工具列表和主备服务地址，不返回密码。

### `file_transfer(session_id, direction, local_path, remote_path, overwrite=false, max_bytes=67108864)`

- `direction`: `to_board`（电脑 → 板端）或 `from_board`（板端 → 电脑）。
- `local_path`: 运行 SerialTelnetBridge 的电脑上的路径。
- `remote_path`: 板端绝对文件路径。
- `overwrite`: 默认不覆盖已有目标。
- `max_bytes`: 默认 64 MiB，可设置到 1 GiB；串口兜底更适合小文件。

```json
{
  "session_id": "此前 serial_attach 返回的会话 ID",
  "direction": "to_board",
  "local_path": "C:\\work\\test.sh",
  "remote_path": "/tmp/test.sh"
}
```

校验大小及 SHA-256（没有则用 MD5），通过后将临时文件发布到目标路径。
不会自动执行上传文件，不保留源文件权限/时间戳。不能用于 U-Boot 或 AT 终端。

结果包含 `success`、`transport`、`bytes`、`checksum_algorithm`、`checksum`、`verified`、
`attempts`、`cleanup`、`cleanup_pending`、`device_temp_cleaned`。

同一 COM 在整个传输期间保留独占 AI 操作权；detach 或取消请求阻止后续串口写入。
取消不等于终止板端进程。`device_command_uncertain` 时先读取/恢复终端状态，不要盲目重试。
本版是同步 MCP 调用，大文件需客户端配置足够长的请求超时。

### `file_cleanup()`

只删除本程序 SQLite 清理日志中记录的随机 `stb-…` 中转对象，不扫描删除其他文件。
正常完成及确定失败都会立即尝试删除。失败的 DELETE 保留记录，下次传输前自动重试，
也可调用本工具；应用重启后记录仍保留。

板端命令不确定时，PUT 可能继续写入，因此保留清理记录；先确认板端上传结束再调用清理。
此类记录不会在下一次传输前自动删除，需恢复终端后显式调用 `file_cleanup`。
`cleanup_pending=true` 表示尚未清理完成。设备侧清理无法确认时返回 `device_temp_paths`。

## 凭据及可见输出

密码输入默认隐藏，存于本机 QSettings，HTTP 服务使用 Basic 认证。
板端命令需要认证头，串口原始回显及 Telnet 可能看到其 Base64 编码形式；Base64 不是加密。
工具结果不返回密码或认证头。

## 验证范围

Ingenic 板已实测主、备用 WebDAV 和 Base64 双向传输，使用包含所有字节值的测试文件，
完成 MD5、逐字节一致性验证及中转清理。备用切换通过注入不可连接主端点验证；
Base64 通过强制选择离线分支验证，没有修改板端网络。
当前板没有 XMODEM 工具，该协议通过主机协议模拟测试，尚未板端实测。
