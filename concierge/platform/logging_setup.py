"""JSON-line logging to stdout (systemd sends stdout to journald).

Usage in any module:

    from concierge.platform.logging_setup import log_event
    log_event("graph_list_done", count=42, ms=310)

Every line automatically carries the current request_id (set once per
inbound WhatsApp message), so one `journalctl ... | grep req_xxx` shows
everything that happened for one MD question.

Rules: never log tokens, secrets, email bodies or bodyPreview.
Known secret values are redacted as a safety net anyway.
"""

import json
import logging
import sys
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

_request_id: ContextVar[str] = ContextVar("request_id", default="-")
_tenant: ContextVar[str] = ContextVar("tenant", default="-")
_secrets_to_redact: list[str] = []

logger = logging.getLogger("concierge")


def new_request_id() -> str:
    """Create a request id, make it current for this task, and return it."""
    rid = "req_" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "_" + uuid.uuid4().hex[:6]
    _request_id.set(rid)
    return rid


def set_request_id(rid: str) -> None:
    _request_id.set(rid)


def set_tenant(slug: str | None) -> None:
    """Which client's bot the current task is working for; added to every log line."""
    _tenant.set(slug or "-")


def current_request_id() -> str:
    return _request_id.get()


def _redact(text: str) -> str:
    for secret in _secrets_to_redact:
        text = text.replace(secret, "[REDACTED]")
    return text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "event": record.getMessage(),
            "request_id": _request_id.get(),
        }
        if _tenant.get() != "-":
            data["tenant"] = _tenant.get()
        data.update(getattr(record, "fields", {}))
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return _redact(json.dumps(data, default=str, ensure_ascii=False))


def setup_logging(level: str = "INFO", secrets: list[str] | None = None) -> None:
    """Call once at startup."""
    _secrets_to_redact.clear()
    _secrets_to_redact.extend(secrets or [])
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.handlers = [handler]
    logger.setLevel(level.upper())
    logger.propagate = False


def log_event(event: str, level: str = "info", exc_info: bool = False, **fields) -> None:
    """Log one event with structured fields."""
    getattr(logger, level)(event, extra={"fields": fields}, exc_info=exc_info)
