"""Structured JSON logging with secret redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

_SECRET_PATTERNS = (
    re.compile(r"sb_secret_[A-Za-z0-9_\-]+"),
    re.compile(r"sb_publishable_[A-Za-z0-9_\-]+"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    re.compile(
        r"(?i)\b(api[_-]?key|apikey|authorization|token|secret|password)"
        r"(\s*[=:]\s*)[^\s,;\"']+"
    ),
)

_STANDARD_ATTRS = {
    "name",
    "msg",
    "args",
    "levelname",
    "levelno",
    "pathname",
    "filename",
    "module",
    "exc_info",
    "exc_text",
    "stack_info",
    "lineno",
    "funcName",
    "created",
    "msecs",
    "relativeCreated",
    "thread",
    "threadName",
    "processName",
    "process",
    "taskName",
}


def redact_text(value: Optional[str]) -> str:
    """Remove credentials from arbitrary text before it reaches a log sink."""
    if not value:
        return ""
    out = str(value)
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub(
            lambda m: (m.group(1) + m.group(2) + "***") if m.lastindex == 2 else "***",
            out,
        )
    return out


def safe_url_for_log(url: str) -> str:
    """Mask query credentials and cap the length of a URL for logs."""
    if not url:
        return ""
    cleaned = re.sub(
        r"(?i)([?&](?:api_key|apikey|token|access_token|key|secret|password|sig|signature)=)[^&#]*",
        r"\1***",
        str(url),
    )
    return cleaned[:500]


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with extra fields and redaction."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key in _STANDARD_ATTRS or key.startswith("_"):
                continue
            payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        text = json.dumps(payload, ensure_ascii=False, default=str)
        return redact_text(text)


def configure_logging(
    level: str = "INFO",
    stream: Any = None,
    logger_name: str = "extractor",
) -> logging.Logger:
    logger = logging.getLogger(logger_name)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    return logger


def log_extra(**values: Any) -> Mapping[str, Any]:
    """Small helper so call sites stay readable and consistently named."""
    return {key: value for key, value in values.items() if value is not None}
