# Serial Low-Latency Read Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Deliver interactive serial bytes immediately after the first byte arrives while retaining bounded burst batching.

**Architecture:** SerialWorker keeps its existing thread and 100 ms blocking timeout. Each loop reads one byte to wake promptly, then reads up to read_size - 1 bytes already reported by in_waiting and emits one combined callback.

**Tech Stack:** Python 3.11+, pyserial, threading, pytest, Ruff.

## Global Constraints

- Keep SerialWorker public methods and callback/error semantics unchanged.
- Keep default read_size at 4096 and read_timeout at 0.1 seconds.
- Do not replace the blocking thread with polling or asyncio.
- Read at most read_size bytes per callback.
- Every implementation change must follow a failing test.

---

### Task 1: Model immediate serial-buffer reads in tests

**Files:**

- Modify: tests/test_serial_worker.py

**Interfaces:**

- Consumes: FakeSerial.read(size) and queued byte blocks.
- Produces: FakeSerial.in_waiting and size-respecting reads that model pyserial buffering.

- [ ] **Step 1: Update FakeSerial and write failing behavior tests**

Add an internal bytearray. FakeSerial.read(size) must first consume buffered bytes; otherwise it receives the next queue item, buffers it, and returns at most size bytes. Add:

~~~python
@property
def in_waiting(self) -> int:
    return len(self._read_buffer)
~~~

Replace the fixed-size read test with these assertions:

~~~python
def test_read_delivers_available_burst_after_one_blocking_byte() -> None:
    worker, serial, errors = make_worker(read_size=4)
    delivered = []
    delivered_event = threading.Event()

    open_worker(worker, errors, lambda data: (delivered.append(data), delivered_event.set()))
    serial.read_items.put(b"abc")

    assert delivered_event.wait(timeout=1)
    assert delivered == [b"abc"]
    assert serial.read_sizes[:2] == [1, 2]
    worker.close()
~~~

Add a capped burst test with read_size=3 and queued b"abcd"; assert the first callback is b"abc", all delivered bytes join to b"abcd", and read sizes begin [1, 2, 1].

Add a single-byte test whose callback snapshots read_sizes and proves only read(1) occurred before b"x" was delivered.

- [ ] **Step 2: Run tests and verify RED**

Run: python -m pytest tests/test_serial_worker.py -q

Expected: new tests fail because production still calls read(read_size) first.

### Task 2: Implement first-byte wakeup and immediate drain

**Files:**

- Modify: src/serial_telnet_bridge/serial_worker.py
- Test: tests/test_serial_worker.py

**Interfaces:**

- Consumes: connection.read(size), connection.in_waiting, self._read_size.
- Produces: one callback containing the first byte plus currently buffered bytes, capped at read_size.

- [ ] **Step 1: Implement minimal read-loop change**

Inside the existing SERIAL_ERRORS try block:

~~~python
data = connection.read(1)
if data:
    remaining_capacity = self._read_size - len(data)
    available = min(max(int(connection.in_waiting), 0), remaining_capacity)
    if available:
        data += connection.read(available)
~~~

Validate read_size is positive in SerialWorker.__init__ with ValueError("read_size must be positive").

- [ ] **Step 2: Run focused tests and verify GREEN**

Run: python -m pytest tests/test_serial_worker.py -q

Expected: all SerialWorker tests pass.

- [ ] **Step 3: Run adjacent and full regression**

Run:

~~~powershell
python -m pytest tests/test_serial_worker.py tests/test_controller.py -q
python -m pytest -q
python -m ruff check src tests main.py
~~~

Expected: all commands exit 0.

- [ ] **Step 4: Commit**

~~~powershell
git add src/serial_telnet_bridge/serial_worker.py tests/test_serial_worker.py
git commit -m "fix: 降低串口交互读取延迟"
~~~

### Task 3: Verify on the physical board

**Files:**

- No source changes.

**Interfaces:**

- Consumes: COM12 at 115200 8N1 and the production SerialWorker/TelnetServer pipeline.
- Produces: measured empty-Enter round-trip latency.

- [ ] **Step 1: Run five complete bridge round trips**

Use the same headless measurement as diagnosis: start production SerialWorker and TelnetServer, connect with telnetlib3, send an empty CR five times, and measure time to first response byte.

Expected: average is below 20 ms, compared with the previous 110.54 ms.

- [ ] **Step 2: Report exact samples and preserve hardware state**

Close the Telnet client, server, and COM12 in finally blocks. Report average, individual samples, response sizes, and any errors.

