import contextvars
import datetime
import json
import logging
from typing import Any

request_id_var = contextvars.ContextVar("fedi_request_id", default=None)


class FediJsonFormatter(logging.Formatter):
    """Format log records as JSON lines for ActivityPub events."""

    def format(self, record: logging.LogRecord) -> str:  # type: ignore[override]
        data: dict[str, Any] = {
            "ts": datetime.datetime.utcnow().isoformat(),
            "level": record.levelname,
            "evt": record.getMessage(),
        }
        rid = getattr(record, "request_id", None) or request_id_var.get()
        if rid:
            data["request_id"] = rid
        # Include any extra attributes present on the record
        for attr in [
            "phase",
            "user",
            "actor",
            "remote_actor",
            "follower_id",
            "activity_id",
            "delivery_id",
            "status",
            "elapsed_ms",
            "target_host",
            "target_url",
            "using_shared_inbox",
            "retry_count",
            "backoff_s",
            "error_class",
            "error_msg",
            "content_type",
            "resource",
            "href",
            "accept_header",
            "vary_accept",
            "actor_id",
            "inbox",
            "outbox",
            "followers",
            "public_key_id",
            "ap_type",
            "object_id",
            "has_signature",
            "has_digest",
            "ok",
            "key_id",
            "owner",
            "state",
            "http_status",
            "last_http_status",
            "state_transition",
            "reason",
            "count_followers",
            "queued_n",
            "delivery_ids",
            "headers_signed",
            "body_size",
            "timeout_s",
            "next_backoff_s",
            "match_actor_href",
            "signing_string",
            "from_",
            "to",
        ]:
            if hasattr(record, attr) and getattr(record, attr) is not None:
                key = "from" if attr == "from_" else attr
                data[key] = getattr(record, attr)
        return json.dumps(data, default=str)


def log_event(evt: str, level: int = logging.INFO, logger: logging.Logger | None = None, **fields: Any) -> None:
    """Emit a structured log ``evt`` with ``fields``."""
    if logger is None:
        logger = logging.getLogger("fedi")
    logger.log(level, evt, extra=fields)
