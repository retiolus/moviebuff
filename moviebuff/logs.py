import contextvars
import hashlib
import logging
import os
from typing import Any

# Context variable holding the current request id
request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)

# Fields that should never expose their raw value
_SENSITIVE = {"signature", "digest", "authorization", "privatekey", "webpush_private_key"}


def _redact(key: str, value: Any) -> Any:
    if key.lower() in _SENSITIVE:
        return "[REDACTED]"
    return value


def log_evt(
    evt: str, *, level: str | int = "INFO", logger: logging.Logger | None = None, **fields: Any
) -> None:
    """Emit a structured log event.

    Parameters
    ----------
    evt:
        Event name.
    level:
        Logging level (string or int).
    logger:
        Optional custom logger, defaults to ``logging.getLogger('fedi')``.
    fields:
        Arbitrary structured fields to attach to the log.
    """
    if logger is None:
        logger = logging.getLogger("fedi")

    clean: dict[str, Any] = {}
    for key, value in fields.items():
        if key == "body":
            if (
                os.getenv("AP_DEBUG_BODIES", "").lower() == "true"
                or os.getenv("LOG_REQUESTS", "").lower() == "true"
            ):
                body_bytes = value if isinstance(value, (bytes, bytearray)) else str(value).encode()
                clean["body_preview"] = body_bytes[:2048].decode("utf-8", "replace")
                clean["body_sha256"] = hashlib.sha256(body_bytes).hexdigest()
                clean["body_size"] = len(body_bytes)
            continue
        clean[key] = _redact(key, value)

    rid = request_id_var.get()
    if rid and "request_id" not in clean:
        clean["request_id"] = rid

    lvl = getattr(logging, level) if isinstance(level, str) else level
    logger.log(lvl, evt, extra=clean)


def get_request_id() -> str | None:
    """Return the current request id if any."""
    return request_id_var.get()


def set_request_id(request_id: str) -> contextvars.Token:
    """Set ``request_id`` in the context var and return the token."""
    return request_id_var.set(request_id)
