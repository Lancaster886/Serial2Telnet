"""Application logging setup that remains safe during GUI startup."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtCore import QStandardPaths

APP_LOGGER_NAME = "serial_telnet_bridge"
_HANDLER_MARKER = "_serial_telnet_bridge_handler"
_LOG_FILE_NAME = "serial_telnet_bridge.log"
_MAX_LOG_BYTES = 2 * 1024 * 1024
_BACKUP_COUNT = 3
_LOG_FORMAT = "%(asctime)s %(threadName)s %(levelname)s %(name)s: %(message)s"


def configure_logging(base_dir: Path | None = None) -> Path:
    """Configure the application logger and return its intended log directory.

    Failure to create a log file is deliberately non-fatal so it cannot prevent
    the GUI from starting. This setup never logs serial or client payloads.
    """
    base = base_dir or Path(
        QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
    )
    log_directory = base / "logs"
    logger = logging.getLogger(APP_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if any(getattr(handler, _HANDLER_MARKER, False) for handler in logger.handlers):
        return log_directory

    formatter = logging.Formatter(_LOG_FORMAT)
    try:
        log_directory.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = RotatingFileHandler(
            log_directory / _LOG_FILE_NAME,
            maxBytes=_MAX_LOG_BYTES,
            backupCount=_BACKUP_COUNT,
            encoding="utf-8",
        )
    except OSError:
        handler = logging.StreamHandler(sys.stderr)

    handler.setFormatter(formatter)
    setattr(handler, _HANDLER_MARKER, True)
    logger.addHandler(handler)
    return log_directory
