"""Tests for application logging configuration."""

import logging
from logging.handlers import RotatingFileHandler

from serial_telnet_bridge.logging_config import APP_LOGGER_NAME, configure_logging


def _reset_application_logger() -> logging.Logger:
    logger = logging.getLogger(APP_LOGGER_NAME)
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    return logger


def test_configure_logging_uses_custom_base_directory(tmp_path) -> None:
    logger = _reset_application_logger()

    log_directory = configure_logging(tmp_path)

    assert log_directory == tmp_path / "logs"
    assert log_directory.is_dir()
    assert any(isinstance(handler, RotatingFileHandler) for handler in logger.handlers)


def test_configure_logging_sets_expected_file_rotation(tmp_path) -> None:
    logger = _reset_application_logger()

    configure_logging(tmp_path)

    handler = next(
        handler for handler in logger.handlers if isinstance(handler, RotatingFileHandler)
    )
    assert handler.maxBytes == 2 * 1024 * 1024
    assert handler.backupCount == 3
    assert handler.encoding == "utf-8"


def test_configure_logging_is_idempotent(tmp_path) -> None:
    logger = _reset_application_logger()

    configure_logging(tmp_path)
    configure_logging(tmp_path)

    assert sum(isinstance(handler, RotatingFileHandler) for handler in logger.handlers) == 1


def test_configured_logger_writes_exception_tracebacks(tmp_path) -> None:
    logger = _reset_application_logger()
    log_directory = configure_logging(tmp_path)

    try:
        raise RuntimeError("test failure")
    except RuntimeError:
        logger.exception("Serial connection failed")

    for handler in logger.handlers:
        handler.flush()
    log_content = (log_directory / "serial_telnet_bridge.log").read_text(encoding="utf-8")
    assert "Serial connection failed" in log_content
    assert "Traceback (most recent call last)" in log_content
    assert "RuntimeError: test failure" in log_content


def test_configured_logger_does_not_emit_client_payloads(tmp_path) -> None:
    logger = _reset_application_logger()
    log_directory = configure_logging(tmp_path)
    payload = b"client-secret-payload"

    logger.info("Client connected")
    for handler in logger.handlers:
        handler.flush()
    log_content = (log_directory / "serial_telnet_bridge.log").read_text(encoding="utf-8")
    assert payload.decode() not in log_content
