import contextvars
import logging
from typing import Any

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "request_id", default=None
)

# Fields that never expose their raw value.
_SENSITIVE = {"signature", "digest", "authorization", "privatekey", "webpush_private_key"}


def _redact(key: str, value: Any) -> Any:
    if key.lower() in _SENSITIVE:
        return "[REDACTED]"
    return value


def log_evt(
    evt: str, *, level: str | int = "INFO", logger: logging.Logger | None = None, **fields: Any
) -> None:
    """Emit a structured log event, on the ``fedi`` logger unless ``logger`` is given."""
    if logger is None:
        logger = logging.getLogger("fedi")

    clean: dict[str, Any] = {key: _redact(key, value) for key, value in fields.items()}

    rid = request_id_var.get()
    if rid and "request_id" not in clean:
        clean["request_id"] = rid

    lvl = getattr(logging, level) if isinstance(level, str) else level
    logger.log(lvl, evt, extra=clean)
