# Telnetlib3 Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Replace the handwritten Telnet parser with telnetlib3 while preserving the bridge public API, raw serial bytes, backpressure isolation, and lifecycle behavior.

**Architecture:** TelnetServer remains Controller's synchronous boundary, but owns an asyncio event loop in a dedicated thread. It starts a telnetlib3 server in raw-byte mode, creates a bounded application session per negotiated client, and delegates every Telnet command and option to telnetlib3.

**Tech Stack:** Python 3.11+, asyncio, telnetlib3 4.x, PySide6, pyserial, pytest, Ruff, PyInstaller.

## Global Constraints

- Target Windows 10/11; serial and Telnet core code stays platform-neutral.
- Add exactly telnetlib3>=4.0.5,<5 to pyproject.toml and requirements.txt.
- Use encoding=False for all application-facing telnetlib3 I/O.
- Do not retain, copy, or extend the handwritten IAC state machine.
- Keep TelnetServer.start(), broadcast(), stop(), is_listening, and bound_address compatible with Controller.
- Retain per-client CRLF/CR-NUL normalization and bounded slow-client disconnection.
- Delegate ECHO, SGA, BINARY, TTYPE, NAWS, LINEMODE, CHARSET, NEW_ENVIRON, IAC escaping, and subnegotiation to telnetlib3.
- Do not enable TLS or compression.
- Every production-code change follows a visible failing test.

---

## File Structure

| File | Responsibility |
| --- | --- |
| pyproject.toml | Constrained runtime dependency declaration. |
| requirements.txt | Standalone runtime installation dependency. |
| src/serial_telnet_bridge/telnet_server.py | Event-loop thread, telnetlib3 server, client sessions, queues, and lifecycle adapter. |
| src/serial_telnet_bridge/telnet_input.py | Retained CRLF/CR-NUL normalizer. |
| tests/test_telnet_server.py | Loopback integration and lifecycle tests. |
| src/serial_telnet_bridge/telnet_protocol.py | Deleted; library replaces it. |
| tests/test_telnet_protocol.py | Deleted with the handwritten parser. |
| README.md | Telnet-mode client compatibility and literal question-mark behavior. |
| packaging/SerialTelnetBridge.spec | Only receives explicit missing-import entries if a build proves one is needed. |

### Task 1: Add and verify the runtime dependency

**Files:**

- Modify: pyproject.toml
- Modify: requirements.txt
- Test: tests/test_telnet_server.py

**Interfaces:**

- Consumes: PyPI package telnetlib3>=4.0.5,<5.
- Produces: An importable telnetlib3 package for production and tests.

- [ ] **Step 1: Write the failing dependency-boundary test**

Add this import and test before dependency metadata changes:

~~~python
import telnetlib3


def test_telnet_library_is_available() -> None:
    assert tuple(map(int, telnetlib3.__version__.split(".")[:2])) >= (4, 0)
~~~

- [ ] **Step 2: Run the test to verify it fails**

Run: python -m pytest tests/test_telnet_server.py::test_telnet_library_is_available -q

Expected: collection fails with ModuleNotFoundError for telnetlib3.

- [ ] **Step 3: Declare and install the dependency**

Add the exact entry after pyserial in both files:

~~~toml
"telnetlib3>=4.0.5,<5",
~~~

~~~text
telnetlib3>=4.0.5,<5
~~~

Run: python -m pip install -e ".[dev]"

- [ ] **Step 4: Run the dependency test to verify it passes**

Run: python -m pytest tests/test_telnet_server.py::test_telnet_library_is_available -q

Expected: PASS.

- [ ] **Step 5: Commit**

~~~powershell
git add pyproject.toml requirements.txt tests/test_telnet_server.py
git commit -m "build: 引入 telnetlib3 协议依赖"
~~~

### Task 2: Replace the protocol layer with a telnetlib3-backed adapter

**Files:**

- Modify: src/serial_telnet_bridge/telnet_server.py
- Modify: tests/test_telnet_server.py
- Delete: src/serial_telnet_bridge/telnet_protocol.py
- Delete: tests/test_telnet_protocol.py

**Interfaces:**

- Consumes: TelnetConfig, TelnetInputNormalizer, telnetlib3.create_server(), and the existing public TelnetServer API.
- Produces: the existing TelnetServer API with all Telnet negotiation handled by telnetlib3.

- [ ] **Step 1: Write failing loopback contract tests**

Before changing telnet_server.py, replace handwritten-parser assertions with these real-socket tests:

~~~python
def test_new_client_receives_telnet_negotiation() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        assert b"\xff" in _recv_until_iac_command(client)
    finally:
        client.close()
        server.stop()


def test_tab_backspace_and_arrow_sequence_reach_serial_callback() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        _complete_basic_telnet_negotiation(client)
        client.sendall(b"\t\x08\x7f\x1b[A")
        assert _wait_until(lambda: recorder.data == [b"\t\x08\x7f\x1b[A"])
    finally:
        client.close()
        server.stop()


def test_iac_negotiation_never_reaches_serial_callback() -> None:
    server, recorder = _start_real_server()
    client = _connect(server)
    try:
        client.sendall(b"\xff\xfb\x18")
        assert _wait_until(lambda: recorder.data == [])
    finally:
        client.close()
        server.stop()
~~~

Implement the first helper with a short timeout and 512-byte maximum. Implement the second helper so it replies only to recognized IAC WILL/DO commands; it must not parse application data or assert library internals.

Add an output test: broadcast b"a\xffb" and assert that, after negotiation bytes, the raw client stream contains b"a\xff\xffb".

- [ ] **Step 2: Run tests to verify expected failure**

Run: python -m pytest tests/test_telnet_server.py -q

Expected: the initial-negotiation test fails because the old server sends no initial Telnet negotiation.

- [ ] **Step 3: Implement the smallest adapter**

Rewrite telnet_server.py around these units:

~~~python
class _ClientSession:
    async def run(self) -> None: ...
    def enqueue(self, data: bytes) -> None: ...
    def close(self) -> None: ...


class TelnetServer:
    def start(self, config, on_client_data, on_client_count, on_error) -> None: ...
    def broadcast(self, serial_data: bytes) -> None: ...
    def stop(self, join_timeout: float = 2.0) -> None: ...
~~~

In start(), create a dedicated event-loop thread and synchronously wait on threading.Event. In that thread call:

~~~python
await telnetlib3.create_server(
    config.host,
    config.port,
    shell=self._open_client,
    encoding=False,
    line_mode=False,
    compression=None,
)
~~~

Record the bound address from the returned server socket. Store startup exceptions and re-raise them from start() after the ready event fires.

Each session owns asyncio.Queue[bytes | object], TelnetInputNormalizer, reader task, and sender task. The reader reads bytes, normalizes CRLF/CR-NUL, and invokes on_client_data only for non-empty application bytes. The sender calls writer.write(data) followed by await writer.drain(); it never escapes IAC itself.

broadcast() copies the bytes and schedules queue insertion with loop.call_soon_threadsafe(). Queue-full closes only that client. It never performs socket I/O.

stop() schedules a shutdown coroutine: close the asyncio server, close all writers, await session tasks, then stop the loop. It uses one shared deadline to join the thread and treats repeated calls or late callbacks as no-ops.

Remove every import and reference to TelnetProtocolParser and escape_outgoing, then delete both obsolete files.

- [ ] **Step 4: Verify focused behavior**

Run: python -m pytest tests/test_telnet_input.py tests/test_telnet_server.py -q

Expected: PASS, including negotiation, Tab/backspace/arrow bytes, CR normalization, automatic IAC quoting, client isolation, listener errors, restart, and idempotent stop.

- [ ] **Step 5: Verify migration boundary**

Run:

~~~powershell
rg -n "TelnetProtocolParser|escape_outgoing|telnet_protocol" src tests
python -m ruff check src/serial_telnet_bridge/telnet_server.py tests/test_telnet_server.py tests/test_telnet_input.py
~~~

Expected: rg has no production/test references and Ruff exits 0.

- [ ] **Step 6: Commit**

~~~powershell
git add src/serial_telnet_bridge/telnet_server.py src/serial_telnet_bridge/telnet_input.py tests/test_telnet_server.py tests/test_telnet_input.py
git rm src/serial_telnet_bridge/telnet_protocol.py tests/test_telnet_protocol.py
git commit -m "feat: 使用 telnetlib3 处理完整 Telnet 协商"
~~~

### Task 3: Preserve controller integration and document client behavior

**Files:**

- Modify: README.md
- Modify: tests/test_controller.py only if it exposes a changed observable integration behavior.

**Interfaces:**

- Consumes: unchanged TelnetServer API.
- Produces: Chinese documentation of full Telnet negotiation and manual terminal acceptance checks.

- [ ] **Step 1: Verify Controller contract**

Run: python -m pytest tests/test_controller.py -q

Expected: PASS. If it instead fails because an assertion references the removed parser, replace only that assertion with the observable contract that a client byte callback preserves fake serial worker payload and byte count.

- [ ] **Step 2: Update README after adapter tests are green**

Replace the minimal filtering description with:

~~~markdown
- Telnet 会话使用完整协议协商；ECHO、SGA、BINARY、终端类型和窗口尺寸等由协议库处理。串口应用数据保持为原始 bytes，数据中的 IAC 会按 Telnet 规范自动转义。
- 不会按字符过滤 ?；它可能是设备的合法输出。Telnet 协商和子协商数据不会写入串口。
~~~

Add Xshell, Windows Telnet, and Ubuntu Telnet manual checks for Tab completion, Backspace/Delete, arrow-key history, single echo, and single command execution.

- [ ] **Step 3: Verify documentation-adjacent behavior**

Run:

~~~powershell
python -m pytest tests/test_controller.py tests/test_telnet_input.py tests/test_telnet_server.py -q
python -m ruff check src tests main.py
~~~

Expected: both exit 0.

- [ ] **Step 4: Commit**

~~~powershell
git add README.md tests/test_controller.py
git commit -m "docs: 说明完整 Telnet 协商与终端兼容性"
~~~

### Task 4: Verify packaging and full regression suite

**Files:**

- Modify: packaging/SerialTelnetBridge.spec only after a verified missing-import build failure.

**Interfaces:**

- Consumes: production entry point and declared runtime dependencies.
- Produces: onedir build with Telnet dependencies and no broad collection rule.

- [ ] **Step 1: Run full automated suite**

Run:

~~~powershell
python -m pytest -q
python -m ruff check src tests main.py
~~~

Expected: both exit 0.

- [ ] **Step 2: Run Windows onedir build**

Run: packaging\build_windows.bat

Expected: exit 0 and dist\SerialTelnetBridge\SerialTelnetBridge.exe exists.

- [ ] **Step 3: Repair only a proven PyInstaller collection gap**

If the build reports a missing telnetlib3, wcwidth, blessed, jinxed, or ansicon module, add only that module to hiddenimports, rerun the build, and retain the minimal entry. If build succeeds, leave the spec unchanged.

- [ ] **Step 4: Commit only if packaging changed**

~~~powershell
git add packaging/SerialTelnetBridge.spec
git commit -m "build: 收集 Telnet 运行时依赖"
~~~

Do not create an empty commit.

### Task 5: Real-device acceptance and handoff

**Files:**

- No source changes.

**Interfaces:**

- Consumes: built bridge, physical serial board, Xshell, Windows Telnet, Ubuntu Telnet.
- Produces: user-visible verification of interactive terminal behavior.

- [ ] **Step 1: Run final automated verification**

Run:

~~~powershell
python -m pytest -q
python -m ruff check src tests main.py
git status --short
~~~

Expected: tests and Ruff exit 0, with no uncommitted project changes.

- [ ] **Step 2: Perform physical acceptance**

With Xshell, Windows Telnet, and Ubuntu Telnet connected to the real board, verify:

1. Typed characters have a single visible echo.
2. Tab invokes board-Shell completion.
3. Backspace/Delete leaves no ^H.
4. Up/Down access command history.
5. Enter executes once.
6. A second client still receives serial output after the first disconnects.

- [ ] **Step 3: Report unavailable hardware verification honestly**

If the development environment cannot access the physical board or named clients, report automated evidence and list the six manual checks as the required user acceptance test. Do not claim physical behavior passed without this run.

