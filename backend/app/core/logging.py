"""Structured logging with request/message correlation.

Why hand-rolled instead of structlog
------------------------------------
We need exactly two things: JSON lines, and automatic injection of ambient
context (``request_id``, ``user_id``, ``organization_id``, ``trip_id`` ...) into
every record emitted while handling a request or a telemetry message.  That is
~80 lines of stdlib ``logging`` plus ``contextvars``, and it avoids adding a
dependency whose main value we would not use.

Ambient context lives in a ``ContextVar``, which is the correct primitive here:
each asyncio task inherits a copy at creation, so a `TaskGroup` of telemetry
processors never sees another task's ``vehicle_id``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
import time
from contextvars import ContextVar
from typing import Any, Iterator, MutableMapping

_log_context: ContextVar[MutableMapping[str, Any]] = ContextVar("log_context")

# Attributes present on every LogRecord; anything else was passed as `extra`
# and therefore belongs in the JSON output.
_RESERVED = frozenset(
    """args asctime created exc_info exc_text filename funcName levelname levelno
    lineno module msecs message msg name pathname process processName
    relativeCreated stack_info thread threadName taskName""".split()
)


def get_log_context() -> MutableMapping[str, Any]:
    try:
        return _log_context.get()
    except LookupError:
        return {}


def bind_log_context(**values: Any) -> None:
    """Merge values into the current task's logging context."""
    current = dict(get_log_context())
    current.update({k: v for k, v in values.items() if v is not None})
    _log_context.set(current)


@contextlib.contextmanager
def log_context(**values: Any) -> Iterator[None]:
    """Scoped context binding; restores the previous mapping on exit."""
    token = _log_context.set({**get_log_context(), **{k: v for k, v in values.items() if v is not None}})
    try:
        yield
    finally:
        _log_context.reset(token)


class ContextFilter(logging.Filter):
    """Copies the ambient context onto each record so formatters can see it."""

    def filter(self, record: logging.LogRecord) -> bool:
        for key, value in get_log_context().items():
            if not hasattr(record, key):
                setattr(record, key, value)
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line — what log shippers and Loki/CloudWatch want."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)
            )
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = _coerce(value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, separators=(",", ":"))


class HumanFormatter(logging.Formatter):
    """Compact single-line format for local development."""

    def format(self, record: logging.LogRecord) -> str:
        base = (
            f"{self.formatTime(record, '%H:%M:%S')} "
            f"{record.levelname:<7} {record.name:<34} {record.getMessage()}"
        )
        extras = {
            k: _coerce(v)
            for k, v in record.__dict__.items()
            if k not in _RESERVED and not k.startswith("_")
        }
        if extras:
            base += "  " + " ".join(f"{k}={v}" for k, v in extras.items())
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return base


def _coerce(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def configure_logging(level: str = "INFO", json_output: bool = True) -> None:
    """Install our handler as the *only* root handler.

    Uvicorn installs its own handlers; we replace them so that access logs and
    application logs share one format and one correlation id.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if json_output else HumanFormatter())
    handler.addFilter(ContextFilter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())

    # Uvicorn's access logger duplicates our request_context middleware log line.
    logging.getLogger("uvicorn.access").disabled = True
    for noisy in ("uvicorn.error", "uvicorn", "sqlalchemy.engine.Engine"):
        logging.getLogger(noisy).propagate = True
        logging.getLogger(noisy).handlers.clear()


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
