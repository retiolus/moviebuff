"""Read queries over a member's connected servers and what those servers sent.

The hook's lookup is one indexed field, run on every event.
"""

from __future__ import annotations

from .models import InboxEvent, MediaServerConnection


def connections_of(user) -> list[MediaServerConnection]:
    """Return every server this member has connected, in the model's own order.

    A list: the panel walks it several times. Plural: one row per member *per service*.
    """
    return list(user.server_connections.all())


def browsable_for(user) -> MediaServerConnection | None:
    """Return the server this member can be offered a link to, or ``None``.

    Run on every film page: signed-out visitors cost no query.
    """
    if not getattr(user, "is_authenticated", False):
        return None
    return user.server_connections.exclude(browse_url="").first()


def by_secret(secret: str) -> MediaServerConnection | None:
    """Return the connection a hook URL names, or ``None`` when nothing answers.

    An empty secret is refused before the database: it must never match a row.
    """
    if not secret:
        return None
    return MediaServerConnection.objects.filter(secret=secret).select_related("user").first()


def recent_events(connection, limit=10) -> list[InboxEvent]:
    """Return the last events this connection sent, whatever came of them.

    Ignored and failed rows included: the question is "is it working".
    """
    return list(connection.events.all()[:limit])
