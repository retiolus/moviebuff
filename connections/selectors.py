"""Read queries over a member's connected servers and what those servers sent.

Two callers read this table and they want opposite things. The hook wants one
row and has only a secret to find it by, on every single event, which is why
that lookup is a single indexed field and nothing else. The settings panel wants
a short history, and wants the part of it a member can still do something about
kept apart from the part that is merely what happened.

Both are here rather than inline so that the hook's lookup stays one query no
matter what the panel later decides it needs to show.
"""

from __future__ import annotations

from .models import JELLYFIN, InboxEvent, MediaServerConnection


def connection_of(user, service=JELLYFIN) -> MediaServerConnection | None:
    """Return the connection a member has for ``service``, or ``None``.

    Singular because the database says it is: one row per member per service, so
    a page asking "is this wired up" gets an answer rather than a list to reason
    about.
    """
    return user.server_connections.filter(service=service).first()


def by_secret(secret: str) -> MediaServerConnection | None:
    """Return the connection a hook URL names, or ``None`` when nothing answers.

    The secret is the only thing an inbound event carries, so an empty one is
    refused before it reaches the database. Otherwise a request that had simply
    lost the last segment of its URL would be asking which connection has no
    secret, and the answer to that must never be a row.

    The member comes along for the ride because every caller of this goes on to
    write something to their account.
    """
    if not secret:
        return None
    return MediaServerConnection.objects.filter(secret=secret).select_related("user").first()


def unresolved_events(connection, limit=10) -> list[InboxEvent]:
    """Return the events this server understood and could not place.

    These are the only ones a member can act on: something was watched, and this
    catalogue holds nothing to attach it to. Shown apart from the rest of the
    history for that reason — a list where the actionable rows are mixed in with
    a week of successes is a list nobody reads.
    """
    return list(connection.events.filter(status=InboxEvent.UNRESOLVED)[:limit])


def recent_events(connection, limit=10) -> list[InboxEvent]:
    """Return the last events this connection sent, whatever came of them.

    Ignored and failed rows included, because the question this answers is not
    "what was written" but "is the thing working at all", and a member whose
    hook is misconfigured needs to see arrivals that led nowhere.
    """
    return list(connection.events.all()[:limit])
