"""Verified file transfers over ordered WebDAV staging or the existing serial bridge."""

import base64
import hashlib
import os
import re
import shlex
import threading
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from .transfer_config import load_endpoints, transfer_directory
from .webdav import CleanupJournal, DavError, WebDav

q = shlex.quote
TOOLS = ("curl", "wget", "nc", "timeout", "base64", "sha256sum", "md5sum",
         "dd", "wc", "rx", "sx", "rb", "sb", "rz", "sz", "stty", "mkfifo", "mknod")


class TransferError(RuntimeError):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.details = details


class Board:
    def __init__(self, hub, sid, cancel):
        self.hub, self.sid, self.cancel = hub, sid, cancel
        self.safe = True
        self.tools = set()
        self.script_paths = []

    def run(self, command, timeout=20000, check=True):
        # Embedded BusyBox line editors can truncate input near 1 KiB, even
        # though the host write succeeded. Stage long commands using short lines.
        if len(command.encode()) > 450:
            script = "/tmp/stb-cmd-" + uuid.uuid4().hex
            self.script_paths.append(script)
            self.run(f"umask 077; set -C; : > {q(script)}")
            try:
                for offset in range(0, len(command), 120):
                    self.run(f"printf %s {q(command[offset:offset + 120])} >> {q(script)}")
                return self.run(f"sh {q(script)}", timeout, check)
            finally:
                if self.safe and not self.cancel.is_set():
                    self.run(f"rm -f {q(script)}")
                    self.script_paths.remove(script)
        if self.cancel.is_set():
            raise TransferError("cancelled")
        token = uuid.uuid4().hex
        framed = f"printf '\\n%s%s\\n' STB_ {q(token)}; {command}"
        result = self.hub.execute(
            self.sid, framed, execution_mode="posix", timeout_ms=timeout,
            max_bytes=65536, cancel=self.cancel,
        )
        if not result.get("command_completed"):
            self.safe = False
            raise TransferError(
                "device_command_uncertain", completion_reason=result["completion_reason"],
                command_id=result.get("command_id"),
                guidance="Read remaining output; do not retry the write or send cleanup blindly.",
            )
        if result["dropped_bytes"] or result["truncated"]:
            raise TransferError("device_output_incomplete")
        pattern = (
            r"(?:^|\n)STB_" + token + r"\r?\n(.*?)\r?\n__MCP_"
            + result["command_id"] + r":\d+\r?\n"
        )
        match = re.search(pattern, result["output"], re.S)
        if not match:
            raise TransferError("device_output_framing_failed")
        if check and result["exit_code"] != 0:
            raise TransferError("device_command_failed", exit_code=result["exit_code"])
        return result["exit_code"], match[1].replace("\r\n", "\n")

    def probe(self):
        _, output = self.run(
            "for t in " + " ".join(TOOLS)
            + '; do if command -v "$t" >/dev/null 2>&1; then printf "%s\\n" "$t"; fi; done'
        )
        self.tools = set(output.splitlines()) & set(TOOLS)
        return sorted(self.tools)

    def metadata(self, path):
        algorithm = "sha256" if "sha256sum" in self.tools else "md5"
        program = algorithm + "sum"
        if program not in self.tools or "wc" not in self.tools:
            raise TransferError("missing_checksum_or_wc")
        _, output = self.run(
            f"test -f {q(path)} && wc -c < {q(path)} && {program} < {q(path)}"
        )
        match = re.fullmatch(r"\s*(\d+)\s+([0-9a-fA-F]{32,64})\s+[^\n]*\n?", output)
        if not match:
            raise TransferError("invalid_device_metadata")
        return int(match[1]), algorithm, match[2].lower()

    def download(self, dav, name, path):
        endpoint = dav.endpoint
        auth = base64.b64encode(f"{endpoint.username}:{endpoint.password}".encode()).decode()
        header = q("Authorization: Basic " + auth)
        url = q(dav.url(name))
        if "curl" in self.tools:
            command = (
                f"curl -f -sS --connect-timeout 8 --max-time 60 -H {header} -o {q(path)} {url}"
            )
        elif "wget" in self.tools:
            command = f"wget -q -T 15 --header {header} -O {q(path)} {url}"
        else:
            return False
        return self.run(command, timeout=90000, check=False)[0] == 0

    def upload(self, dav, name, path, size, scratch):
        endpoint = dav.endpoint
        auth = base64.b64encode(f"{endpoint.username}:{endpoint.password}".encode()).decode()
        if "curl" in self.tools:
            command = (
                "curl -f -sS --connect-timeout 8 --max-time 60 "
                f"-H {q('Authorization: Basic ' + auth)} -T {q(path)} {q(dav.url(name))}"
            )
            return self.run(command, timeout=90000, check=False)[0] == 0
        parsed = urlsplit(dav.url(name))
        if "nc" not in self.tools or parsed.scheme != "http":
            raise TransferError("no_board_http_upload_tool")
        # Old BusyBox wget cannot PUT. nc carries a length-delimited HTTP request;
        # the host subsequently verifies the uploaded file, not nc's exit status alone.
        header = (
            f"PUT {parsed.path} HTTP/1.1\r\nHost: {parsed.netloc}\r\n"
            f"Authorization: Basic {auth}\r\nContent-Length: {size}\r\n"
            "Connection: close\r\n\r\n"
        )
        escaped = header.replace("\r", "\\r").replace("\n", "\\n")
        if "mkfifo" in self.tools:
            fifo = f"mkfifo {q(scratch + '.fifo')}"
        elif "mknod" in self.tools:
            fifo = f"mknod {q(scratch + '.fifo')} p"
        else:
            raise TransferError("no_fifo_creation_tool")
        command = (
            f"{fifo} || exit 1; "
            f"nc -w 15 {q(parsed.hostname)} {parsed.port or 80} "
            f"< {q(scratch + '.fifo')} > {q(scratch)} & p=$!; "
            f"exec 3> {q(scratch + '.fifo')}; "
            f"printf %b {q(escaped)} >&3; cat {q(path)} >&3; "
            f"wait \"$p\"; exec 3>&-; rm -f {q(scratch + '.fifo')}; "
            f"IFS= read -r s < {q(scratch)}; case \"$s\" in "
            "'HTTP/1.1 200 '*|'HTTP/1.1 201 '*|'HTTP/1.1 204 '*|"
            "'HTTP/1.0 200 '*|'HTTP/1.0 201 '*|'HTTP/1.0 204 '*) true;; *) false;; esac"
        )
        return self.run(command, timeout=90000, check=False)[0] == 0


def digest(path, algorithm):
    value = hashlib.new(algorithm)
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(65536), b""):
            value.update(chunk)
    return value.hexdigest()


class TransferService:
    def __init__(self, hub, endpoints=None, directory=None, dav_factory=WebDav):
        self.hub = hub
        self.endpoints = endpoints
        self.directory = directory
        self.dav_factory = dav_factory
        self._journal = None
        self._journal_lock = threading.Lock()

    @property
    def journal(self):
        with self._journal_lock:
            if self._journal is None:
                root = self.directory or transfer_directory()
                root.mkdir(parents=True, exist_ok=True)
                self._journal = CleanupJournal(root / "cleanup.sqlite3")
            return self._journal

    def servers(self):
        endpoints = self.endpoints if self.endpoints is not None else load_endpoints()
        return [self.dav_factory(endpoint, self.journal) for endpoint in endpoints]

    def cleanup(self, cancel=None, include_deferred=True):
        servers = {dav.endpoint.url: dav for dav in self.servers()}
        results = []
        for endpoint, name in self.journal.pending(include_deferred):
            if cancel is not None and cancel.is_set():
                break
            dav = servers.get(endpoint)
            result = dav.delete(name) if dav else {
                "name": name, "deleted": False, "error": "Endpoint no longer configured",
            }
            results.append({"endpoint": endpoint, **result})
        return {"objects": results, "pending_count": len(self.journal.pending())}

    def probe(self, session_id, cancel=None):
        cancel = cancel or threading.Event()
        with self.hub.transaction(session_id):
            board = Board(self.hub, session_id, cancel)
            tools = board.probe()
        return {"tools": tools, "webdav": [d.endpoint.url for d in self.servers()],
                "serial_tools": [t for t in tools if t in {"rx", "sx", "rb", "sb", "rz", "sz"}],
                "base64": "base64" in tools}

    def select(self, board, scratch, cleanup):
        servers = self.servers()
        attempts = []
        reachable = False
        for index, dav in enumerate(servers):
            name = dav.reserve()
            token = uuid.uuid4().hex.encode()
            try:
                dav.put(name, token, len(token))
                reachable = True
                if board.download(dav, name, scratch):
                    _, output = board.run(f"cat {q(scratch)}")
                    if output == token.decode():
                        attempts.append({"server": index + 1, "status": "ready"})
                        return dav, attempts
                attempts.append({"server": index + 1, "status": "board_unreachable"})
            except DavError as error:
                attempts.append({"server": index + 1, "status": "unavailable", "error": str(error)})
            finally:
                cleanup.append(dav.finish(name))
        if not reachable:
            raise TransferError("webdav_unavailable", attempts=attempts)
        return None, attempts

    def transfer(
        self, session_id, direction, local_path, remote_path, overwrite=False,
        max_bytes=64 * 1024 * 1024, cancel=None,
    ):
        cancel = cancel or threading.Event()
        if direction not in {"to_board", "from_board"}:
            raise ValueError("direction must be to_board or from_board")
        if not remote_path.startswith("/") or any(c in remote_path for c in "\x00\r\n"):
            raise ValueError("remote_path must be an absolute POSIX file path")
        if remote_path.endswith("/") or not 1 <= max_bytes <= 1024 * 1024 * 1024:
            raise ValueError("Invalid path or size limit")
        local = Path(local_path).resolve()
        if direction == "to_board":
            if not local.is_file() or local.stat().st_size > max_bytes:
                raise ValueError("Local source missing or exceeds max_bytes")
        elif not local.parent.is_dir() or (local.exists() and not overwrite):
            raise ValueError("Local destination exists or parent directory is missing")
        transfer_id = uuid.uuid4().hex
        local_temp = local.parent / (".stb-" + transfer_id)
        remote_base = remote_path if direction == "to_board" else "/tmp/stb"
        remote_temp = remote_base + ".stb-" + transfer_id
        scratch = "/tmp/stb-probe-" + transfer_id
        cleanup = []
        result = {"transfer_id": transfer_id, "direction": direction, "success": False,
                  "local_path": str(local), "remote_path": remote_path, "cleanup": cleanup}
        self.cleanup(cancel, include_deferred=False)
        with self.hub.transaction(session_id):
            board = Board(self.hub, session_id, cancel)
            try:
                result["tools"] = board.probe()
                if direction == "to_board":
                    if not overwrite:
                        board.run(f"test ! -e {q(remote_path)} && test ! -L {q(remote_path)}")
                    algorithm = "sha256" if "sha256sum" in board.tools else "md5"
                    if algorithm + "sum" not in board.tools:
                        raise TransferError("missing_checksum_tool")
                    size, checksum = local.stat().st_size, digest(local, algorithm)
                else:
                    size, algorithm, checksum = board.metadata(remote_path)
                    if size > max_bytes:
                        raise TransferError("source_exceeds_max_bytes")
                result.update(bytes=size, checksum_algorithm=algorithm, checksum=checksum)
                dav, result["attempts"] = self.select(board, scratch, cleanup)
                if dav is not None:
                    self.network(board, dav, direction, local, local_temp, remote_path,
                                 remote_temp, scratch, size, algorithm, checksum,
                                 max_bytes, cancel, result)
                else:
                    result["fallback_reason"] = "board_cannot_access_webdav"
                    self.serial(board, direction, local, local_temp, remote_path,
                                remote_temp, size, result)
                    self.verify(board, direction, remote_temp, local_temp,
                                size, algorithm, checksum)
                if cancel.is_set():
                    raise TransferError("cancelled")
                if direction == "to_board":
                    # Refuse directories even in overwrite mode: mv must not move into one.
                    condition = f"test ! -d {q(remote_path)}"
                    if not overwrite:
                        condition += f" && test ! -e {q(remote_path)} && test ! -L {q(remote_path)}"
                    board.run(condition + f" && mv {q(remote_temp)} {q(remote_path)}")
                elif overwrite:
                    os.replace(local_temp, local)
                else:
                    os.link(local_temp, local)
                    local_temp.unlink()
                result.update(success=True, verified=True)
            except (TransferError, DavError) as error:
                result.update(error=str(error), **getattr(error, "details", {}))
            except (OSError, ValueError) as error:
                result.update(error=type(error).__name__)
            finally:
                if board.safe and not cancel.is_set():
                    try:
                        board.run(f"rm -f {q(remote_temp)} {q(remote_temp + '.trim')} "
                                  f"{q(scratch)} {q(scratch + '.fifo')}")
                        result["device_temp_cleaned"] = True
                    except (TransferError, ValueError):
                        result["device_temp_cleaned"] = False
                else:
                    result["device_temp_cleaned"] = False
                if not result["device_temp_cleaned"]:
                    result["device_temp_paths"] = [
                        remote_temp, remote_temp + ".trim", scratch, scratch + ".fifo",
                    ] + board.script_paths
                local_temp.unlink(missing_ok=True)
        result["cleanup_pending"] = any(not item["deleted"] for item in cleanup)
        return result

    def network(self, board, selected, direction, local, local_temp, remote, remote_temp,
                scratch, size, algorithm, checksum, max_bytes, cancel, result):
        candidates = self.servers()
        start = next(i for i, dav in enumerate(candidates)
                     if dav.endpoint.url == selected.endpoint.url)
        for dav in candidates[start:]:
            name = dav.reserve()
            try:
                if direction == "to_board":
                    with local.open("rb") as source:
                        dav.put(name, self.chunks(source, cancel), size)
                    if not board.download(dav, name, remote_temp):
                        raise TransferError("board_download_failed")
                else:
                    if not board.upload(dav, name, remote, size, scratch):
                        raise TransferError("board_upload_failed")
                    dav.get(name, local_temp, max_bytes, cancel)
                self.verify(board, direction, remote_temp, local_temp, size, algorithm, checksum)
                result.update(transport="webdav", endpoint=dav.endpoint.url)
                return
            except (DavError, TransferError) as error:
                if not board.safe or cancel.is_set():
                    raise
                if isinstance(error, TransferError) and str(error) not in {
                    "board_download_failed", "board_upload_failed", "checksum_mismatch",
                }:
                    raise
                result["attempts"].append({"endpoint": dav.endpoint.url,
                                           "status": "transfer_failed", "error": str(error)})
            finally:
                if board.safe:
                    result["cleanup"].append(dav.finish(name))
                else:
                    # An unfinished board PUT could recreate a deleted object.
                    dav.journal.defer(dav.endpoint.url, name)
                    dav.journal.release(dav.endpoint.url, name)
                    result["cleanup"].append({
                        "name": name, "deleted": False,
                        "error": "Device operation uncertain; cleanup deferred",
                    })
        raise TransferError("webdav_unavailable")

    @staticmethod
    def chunks(source, cancel):
        while chunk := source.read(65536):
            if cancel.is_set():
                raise DavError("cancelled")
            yield chunk

    @staticmethod
    def verify(board, direction, remote_temp, local_temp, size, algorithm, checksum):
        if direction == "to_board":
            observed_size, observed_algorithm, observed_hash = board.metadata(remote_temp)
        else:
            observed_size = local_temp.stat().st_size
            observed_algorithm, observed_hash = algorithm, digest(local_temp, algorithm)
        if (observed_size, observed_algorithm, observed_hash) != (size, algorithm, checksum):
            raise TransferError("checksum_mismatch")

    def serial(self, board, direction, local, local_temp, remote, remote_temp, size, result):
        from .xmodem_transfer import transfer as modem_transfer

        tool = "rx" if direction == "to_board" else "sx"
        command = tool if tool in board.tools else None
        candidates = ("rz", "rb") if direction == "to_board" else ("sz", "sb")
        for candidate in candidates:
            if command is None and candidate in board.tools:
                _, help_text = board.run(f"{candidate} --help 2>&1", check=False)
                if re.search(r"(?i)(?:--xmodem|-X).*xmodem|xmodem.*(?:--xmodem|-X)", help_text):
                    command = candidate + " -X"
        if command is not None:
            result["transport"] = "xmodem"
            modem_transfer(board, direction, local if direction == "to_board" else local_temp,
                           remote_temp if direction == "to_board" else remote, size, command)
            return
        detected = sorted(board.tools & {"rz", "sz", "rb", "sb"})
        if detected:
            # Do not silently bypass installed protocols or launch an unsupported handshake.
            raise TransferError("serial_protocol_not_supported", detected=detected,
                                supported=["rx/sx or lrzsz -X (XMODEM)"])
        result["transport"] = "base64"
        if "base64" not in board.tools or "dd" not in board.tools:
            raise TransferError("base64_or_dd_missing")
        if direction == "to_board":
            board.run(f"umask 077; set -C; : > {q(remote_temp)}")
            with local.open("rb") as source:
                for chunk in iter(lambda: source.read(192), b""):
                    encoded = base64.b64encode(chunk).decode()
                    board.run(f"printf %s {q(encoded)} | base64 -d >> {q(remote_temp)}")
        else:
            with local_temp.open("xb") as target:
                for offset in range(0, size, 3072):
                    _, output = board.run(
                        f"dd if={q(remote)} bs=3072 skip={offset // 3072} count=1 "
                        "2>/dev/null | base64"
                    )
                    try:
                        chunk = base64.b64decode("".join(output.split()), validate=True)
                    except ValueError:
                        raise TransferError("invalid_base64_output") from None
                    if len(chunk) != min(3072, size - offset):
                        raise TransferError("base64_chunk_size_mismatch")
                    target.write(chunk)
