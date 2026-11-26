"""Qt-free multi-port service. A failed port does not stop the remaining bridges."""

import argparse
import json
import logging
import signal
import threading
import time
from pathlib import Path

import serial
from serial.tools import list_ports

from .headless_config import load_config
from .mcp_server import McpService
from .serial_worker import SerialWorker
from .sessions import SessionHub
from .telnet_server import TelnetServer
from .transfers import TransferService

LOGGER = logging.getLogger(__name__)


def exclusive_serial(**kwargs):
    return serial.Serial(exclusive=True, **kwargs)


class HeadlessBridge:
    def __init__(self, hub, config, worker_factory=None, telnet_factory=TelnetServer):
        self.hub, self.config = hub, config
        self.worker_factory = worker_factory or (
            lambda: SerialWorker(serial_factory=exclusive_serial)
        )
        self.telnet_factory = telnet_factory
        self.worker = self.server = self.channel = None
        self.failed = threading.Event()

    def start(self):
        self.failed.clear()
        worker, server = self.worker_factory(), self.telnet_factory()
        self.worker, self.server = worker, server
        # Each generation captures its own writer and channel, never the next one.
        channel = self.hub.register(self.config, worker.write)
        self.channel = channel

        def error(message, exception):
            channel.set_state("disconnected")
            self.failed.set()
            LOGGER.error("%s: %s (%s)", self.config.serial.port, message, exception)

        def receive(data):
            channel.feed(data)
            server.broadcast(data)

        def transmit(data):
            try:
                worker.write(data)
            except Exception as exception:
                error("Telnet write failed", exception)

        try:
            worker.open(self.config.serial, receive, error)
            server.start(self.config.telnet, transmit, lambda _: None, error)
            if self.failed.is_set():
                raise RuntimeError("Bridge failed during startup")
            channel.set_state("running")
            LOGGER.info("%s -> Telnet %s:%d", self.config.serial.port,
                        self.config.telnet.host, self.config.telnet.port)
        except Exception:
            self.stop()
            raise

    def stop(self):
        if self.channel is not None:
            self.channel.set_state("disconnected")
        try:
            if self.server is not None:
                self.server.stop()
        finally:
            if self.worker is not None:
                self.worker.close()
            self.worker = self.server = None


class HeadlessService:
    def __init__(self, config, bridge_factory=HeadlessBridge):
        self.config = config
        self.hub = SessionHub()
        self.bridges = [bridge_factory(self.hub, item) for item in config.bridges]
        transfers = TransferService(self.hub, config.endpoints, config.state_directory)
        self.mcp = McpService(self.hub, host=config.mcp.host, port=config.mcp.port,
                              token=config.mcp.token, transfer_service=transfers,
                              allowed_hosts=config.allowed_hosts)

    def run(self, stop):
        self.config.state_directory.mkdir(parents=True, exist_ok=True)
        due = [0.0] * len(self.bridges)
        try:
            LOGGER.info("MCP %s", self.mcp.start())
            while not stop.is_set():
                for index, bridge in enumerate(self.bridges):
                    if stop.is_set():
                        break
                    if bridge.failed.is_set():
                        bridge.stop()
                        bridge.failed.clear()
                        due[index] = (time.monotonic() + self.config.reconnect_seconds
                                      if self.config.reconnect_seconds else float("inf"))
                    if bridge.worker is None and time.monotonic() >= due[index]:
                        try:
                            bridge.start()
                        except Exception as error:
                            LOGGER.error("Cannot start %s: %s", bridge.config.serial.port, error)
                            bridge.failed.clear()
                            due[index] = (time.monotonic() + self.config.reconnect_seconds
                                          if self.config.reconnect_seconds else float("inf"))
                stop.wait(0.2)
        finally:
            self.hub.close()
            try:
                self.mcp.stop()
            finally:
                for bridge in self.bridges:
                    bridge.stop()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Headless serial/Telnet/MCP bridge")
    parser.add_argument("--config", type=Path,
                        default=Path("/etc/serial-telnet-bridge/config.toml"))
    parser.add_argument("--check-config", action="store_true")
    parser.add_argument("--list-ports", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.list_ports:
        print(json.dumps([{"device": port.device, "description": port.description}
                          for port in list_ports.comports()], ensure_ascii=False, indent=2))
        return 0
    try:
        config = load_config(args.config)
    except (OSError, ValueError, TypeError) as error:
        # Never include TOML source lines: those may contain credentials.
        LOGGER.error("Configuration invalid (%s); check keys, types and environment variables",
                     type(error).__name__)
        return 2
    if args.check_config:
        print(f"Configuration valid: {len(config.bridges)} bridges, "
              f"{len(config.endpoints)} WebDAVs")
        return 0
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    try:
        HeadlessService(config).run(stop)
    except Exception:
        LOGGER.exception("Service failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
