import contextvars
import json
import logging
import re
import sys
import uuid
from datetime import UTC, datetime
from typing import Any, TextIO

request_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_EXTRA_FIELDS = (
    "method",
    "path",
    "status_code",
    "duration_ms",
    "client_ip",
    "bucket",
    "idempotency_replayed",
    "error_code",
)


class _GharBhojanStreamHandler(logging.StreamHandler[TextIO]):
    """Marker handler so configure_logging replaces only its own stdout handler."""


def sanitize_request_id(raw: str | None) -> str:
    """Accept safe caller-supplied X-Request-ID values or mint a fresh UUID4 hex."""
    if raw:
        candidate = raw.strip()
        if _REQUEST_ID_RE.match(candidate):
            return candidate
    return uuid.uuid4().hex


class JsonFormatter(logging.Formatter):
    """Structured single-line JSON log formatter enriched with request_id."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        req_id = request_id_ctx.get()
        if req_id is not None:
            payload["request_id"] = req_id

        for field in _EXTRA_FIELDS:
            val = getattr(record, field, None)
            if val is not None:
                payload[field] = val

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str)


class TextFormatter(logging.Formatter):
    """Human-readable log formatter including request_id when bound."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
        req_id = request_id_ctx.get()
        req_part = f" [req={req_id}]" if req_id else ""
        base = f"{ts} {record.levelname} {record.name}{req_part}: {record.getMessage()}"
        if record.exc_info:
            return f"{base}\n{self.formatException(record.exc_info)}"
        return base


def configure_logging(*, level: str = "INFO", log_format: str = "json") -> None:
    """Attach our structured formatter to the root logger without stripping test handlers."""
    root = logging.getLogger()
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    root.setLevel(numeric_level)

    # Re-enable app loggers if a third-party fileConfig (e.g. Alembic) disabled existing loggers
    for name, logger_obj in root.manager.loggerDict.items():
        if (name == "gharbhojan" or name.startswith(("gharbhojan.", "app."))) and isinstance(
            logger_obj, logging.Logger
        ):
            logger_obj.disabled = False

    for existing in list(root.handlers):
        if isinstance(existing, _GharBhojanStreamHandler):
            root.removeHandler(existing)

    handler = _GharBhojanStreamHandler(sys.stdout)
    handler.setLevel(numeric_level)
    handler.setFormatter(JsonFormatter() if log_format == "json" else TextFormatter())
    root.addHandler(handler)