"""Obfuscate registered sensitive values in integration log records."""

from __future__ import annotations

import logging
import re
from threading import RLock

_LOGGER_PREFIX = "custom_components.bambu_lab"
_HA_LOGGER = f"{_LOGGER_PREFIX}_HA"


class LogObfuscationFilter(logging.Filter):
    """Replace registered sensitive values in log records."""

    def __init__(self) -> None:
        super().__init__()
        self._replacements: dict[str, tuple[re.Pattern[str], str]] = {}
        self._lock = RLock()

    def add_replacement(self, value: str | None, replacement: str) -> None:
        if not isinstance(value, str) or not value:
            return
        with self._lock:
            self._replacements[value] = (
                re.compile(re.escape(value), re.IGNORECASE),
                replacement,
            )

    def filter(self, record: logging.LogRecord) -> bool:
        with self._lock:
            replacements = sorted(
                self._replacements.items(),
                key=lambda item: len(item[0]),
                reverse=True,
            )

        def redact(value: str) -> str:
            for _, (pattern, replacement) in replacements:
                value = pattern.sub(
                    lambda _, replacement=replacement: replacement, value
                )
            return value

        record.msg = redact(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = redact(
                logging.Formatter().formatException(record.exc_info)
            )
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        for key, value in record.__dict__.items():
            if isinstance(value, str):
                record.__dict__[key] = redact(value)
        return True


LOG_OBFUSCATION_FILTER = LogObfuscationFilter()


def register_obfuscation(value: str | None, replacement: str) -> None:
    """Register a sensitive value and its replacement for log output."""
    LOG_OBFUSCATION_FILTER.add_replacement(value, replacement)


def mask_serial(serial: str) -> str:
    """Keep a serial's first four and last two characters, masking the rest."""
    if len(serial) <= 6:
        return "*" * len(serial)
    return serial[:4] + "*" * (len(serial) - 6) + serial[-2:]


def register_serial(serial: str | None) -> None:
    """Register a printer serial using the integration's serial masking pattern."""
    if isinstance(serial, str) and serial:
        register_obfuscation(serial, mask_serial(serial))


def register_auth_token(auth_token: str | None) -> None:
    """Register an authentication token for replacement with a fixed label."""
    if isinstance(auth_token, str) and auth_token:
        register_obfuscation(auth_token, "AUTH_TOKEN")


def install_logging_filter() -> None:
    """Attach the shared filter to all currently registered integration loggers."""
    for name, logger in list(logging.Logger.manager.loggerDict.items()):
        if not isinstance(logger, logging.Logger):
            continue
        if (
            name == _LOGGER_PREFIX
            or name.startswith(f"{_LOGGER_PREFIX}.")
            or name == _HA_LOGGER
        ) and LOG_OBFUSCATION_FILTER not in logger.filters:
            logger.addFilter(LOG_OBFUSCATION_FILTER)
