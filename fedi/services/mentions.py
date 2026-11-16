"""Somebody naming one of this server's accounts in something they wrote.

A mention that answers nothing is the one thing a peer can send here that
concerns a member and hangs from nothing we hold. Whoever was named is told, and
the note is kept, whether or not anybody here follows its author — as Mastodon
keeps it. Left where its author put it, a note written to the few it names is
one the member can read nowhere: their origin server shows it only to whoever
is signed in there. Kept, it opens on a page of this server's own, read under
the rule every peer's post is (``fedi.audience``), and is answered from there.

Kept as a row and no more (``fedi.services.remote_sync.keep_mention``): a
stranger's note is filed under no title, hung in no thread and shown in no
timeline, so naming a member never puts their words on a page anybody else
reads. A held one waits for a moderator first (``fedi.services.spam``), and
one from an account the member muted or blocked tells them nothing and is not
kept at all.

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
