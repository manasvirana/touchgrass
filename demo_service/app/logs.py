"""Structured logging: every log line is one JSON object on stdout."""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime

# Set per request, so every line written while handling it carries the same ID.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# Attributes every LogRecord already has. Anything else was passed through `extra=`.
_STANDARD_ATTRIBUTES = frozenset(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
    "taskName",
    "color_message",  # added by uvicorn, repeats the message
}


class JsonFormatter(logging.Formatter):
    """Turns a log record into a single line of JSON."""

    def __init__(self, service: str, version: str) -> None:
        super().__init__()
        self._service = service
        self._version = version

    def format(self, record: logging.LogRecord) -> str:
        created = datetime.fromtimestamp(record.created, UTC)
        entry: dict[str, object] = {
            "timestamp": created.isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "service": self._service,
            "version": self._version,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = request_id_var.get()
        if request_id:
            entry["request_id"] = request_id
        if record.exc_info and record.exc_info[0]:
            entry["error_type"] = record.exc_info[0].__name__
            entry["error"] = str(record.exc_info[1])
            entry["stack"] = self.formatException(record.exc_info)
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRIBUTES:
                # setdefault: an extra field can never overwrite a core field.
                entry.setdefault(key, value)
        # default=str writes an unusual value as text instead of losing the line.
        return json.dumps(entry, default=str)


def configure_logging(service: str, version: str, level: str) -> None:
    """Send all logs, including uvicorn's, to stdout as JSON. Safe to call twice."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service, version))

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)

    for name in ("uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True

    # The app writes its own line for each request, so uvicorn's access log is off.
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False

    # httpx logs every outgoing call at INFO, which is mostly noise.
    logging.getLogger("httpx").setLevel(logging.WARNING)
