"""Rotating file logger configuration with secret redaction."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_SECRET_PATTERN = re.compile(
    r"(SPOTIFY_CLIENT_SECRET|DEEZER_ARL|TIDAL_CLIENT_SECRET|TIDAL_ACCESS_TOKEN|Authorization:\s*Bearer)\s*[=:]?\s*([^\s,;]+)",
    re.IGNORECASE,
)


class RedactingFormatter(logging.Formatter):
    """Formatter that masks credential values before writing to disk."""

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        return _SECRET_PATTERN.sub(r"\1=[REDACTED]", formatted)


def setup_logging(log_file: Path, level: str = "INFO") -> logging.Logger:
    """Configure rotating file logging for the `flacify` logger hierarchy."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("flacify")
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.setLevel(numeric_level)

    # Avoid adding duplicate rotating handlers when re-initialized in tests
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        existing.close()

    handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    formatter = RedactingFormatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.propagate = False
    return logger
