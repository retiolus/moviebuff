"""Somebody naming one of this server's accounts in something they wrote.

The ``Mention`` tag and the addressing must both hold: either alone lets a peer notify anybody.
"""

from __future__ import annotations

from fedi.services.addressing import addressed_in
from fedi.utils import same_actor


def mentioned_in(obj: dict):
    tags = obj.get("tag")
    if isinstance(tags, dict):
        tags = [tags]
    for tag in tags if isinstance(tags, list) else []:
        if isinstance(tag, dict) and tag.get("type") == "Mention":
            href = tag.get("href")
            if isinstance(href, str) and href:
                yield href


def speaks_to(activity: dict, obj: dict, actor_id: str) -> bool:
    """Say whether a note both names ``actor_id`` and is addressed to them."""
    if not actor_id or not isinstance(obj, dict):
        return False
    if not any(same_actor(href, actor_id) for href in mentioned_in(obj)):
        return False
    written = [*addressed_in(activity if isinstance(activity, dict) else {}), *addressed_in(obj)]
    return any(same_actor(address, actor_id) for address in written)
