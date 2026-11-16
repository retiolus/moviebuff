import contextvars
import logging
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

    clean: dict[str, Any] = {key: _redact(key, value) for key, value in fields.items()}

    rid = request_id_var.get()
    if rid and "request_id" not in clean:
        clean["request_id"] = rid

    lvl = getattr(logging, level) if isinstance(level, str) else level
    logger.log(lvl, evt, extra=clean)
