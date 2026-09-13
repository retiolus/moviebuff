"""Read queries over a member's connected servers and what those servers sent.

Two callers read this table and they want opposite things. The hook wants one
row and has only a secret to find it by, on every single event, which is why
that lookup is a single indexed field and nothing else. The settings panel wants
every server a member has connected, and for each one a short history — with the
part a member can still do something about kept apart from the part that is
merely what happened.

Both are here rather than inline so that the hook's lookup stays one query no
matter what the panel later decides it needs to show.
"""

from __future__ import annotations

from .models import InboxEvent, MediaServerConnection


def connections_of(user) -> list[MediaServerConnection]:
    """Return every server this member has connected, in the model's own order.

    Plural, and a list rather than a queryset. Plural because a member may run a
    media server and a tracker and a third thing nobody has written yet, and a
    panel built around one of them is a panel that has to be taken apart before
    the second can be drawn — the database has said one row per member *per
    service* since the first migration, and this is the read that finally agrees
    with it. A list because the panel walks it more than once: counting what is
    connected, drawing each of them, and working out which kinds are left to
    offer are three passes over the same handful of rows.
    """
    return list(user.server_connections.all())


def browsable_for(user) -> MediaServerConnection | None:
    """Return the server this member can be offered a link to, or ``None``.

    Asked once per film or series page a member opens, which is why it is one
    indexed read and why it answers before touching the database for anybody
    signed out — the overwhelming majority of those pages are read by people who
    have connected nothing at all.

    An address is the whole of the test. Only a binding writes one, and a binding
    means a plugin of ours is running on the far side to answer the question the
    link asks; a connection made with an API key has nothing listening, so it has
    no address here and is never offered a link that could not work.
    """
    if not getattr(user, "is_authenticated", False):
        return None
    return user.server_connections.exclude(browse_url="").first()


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
