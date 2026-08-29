import datetime
import json
import logging
from typing import Any

from moviebuff.logs import request_id_var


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
            "target_inbox_url",
            "using_shared_inbox",
            "retry_count",
            "backoff_s",
            "backoff_seconds",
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
            "recipients",
            "delivered",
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
            "parent_note_id",
            "parent_reply_ap_id",
            "depth",
            "new",
            "count_followers",
            "queued_n",
            "delivery_ids",
            "headers_signed",
            "body_size",
            "body_preview",
            "body_sha256",
            "signature",
            "digest",
            "Authorization",
            "privateKey",
            "timeout_s",
            "next_backoff_s",
            "match_actor_href",
            "signing_string",
            "from_",
            "to",
            "delete_obj",
            "lookup_method",
            "lookup_val",
            "lookup_found",
            "actor_url",
            "author_url",
            "obj_attrib_url",
            "authorized",
            # Notifications: which kind a line is, which device a push went to,
            # and whether the address it named has gone away. Without a name on
            # this list a field is dropped from the JSON without a word.
            "kind",
            "device_id",
            "gone",
            "devices",
        ]:
            if hasattr(record, attr) and getattr(record, attr) is not None:
                key = "from" if attr == "from_" else attr
                data[key] = getattr(record, attr)
        return json.dumps(data, default=str)
