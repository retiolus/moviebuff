"""Somebody naming one of this server's accounts in something they wrote.

A mention that answers nothing is the one thing a peer can send here that
concerns a member and hangs from nothing we hold. It is read, whoever was named
is told, and that is the whole of it: the note itself is not stored. Keeping it
would mean any server on the network could write rows into this one's tables by
writing somebody's name, and the note is already whole where its author put it.

Two things have to be true together, and neither alone will do. A ``Mention``
tag is what the rest of the Fediverse builds a notification out of; the
addressing is what says the note was meant to reach the person named. A note
that names somebody without addressing them is talking *about* them, and a note
that addresses somebody without naming them is a post that happened to be
delivered — a peer that could raise a line on somebody's page with either one
on its own could raise one on anybody's.
"""

from __future__ import annotations

from fedi.services.addressing import addressed_in
from fedi.utils import same_actor


def mentioned_in(obj: dict):
    """Yield every account a note names in a ``Mention`` tag."""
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
