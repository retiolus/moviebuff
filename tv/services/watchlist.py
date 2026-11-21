from __future__ import annotations

from moviebuff.shelf_rows import retract
from moviebuff.visibility import default_for

from ..models import TvWatchlist, container_field


def set_watchlist(user, subject):
    """Put a show or a season on ``user``'s watchlist — the intention axis.

    Idempotent, and independent of how far they have got: a series watched to the
    end can be set aside again to be rewatched, which is exactly what one column
    holding both could never say. An episode is refused by
    :func:`~tv.models.container_field` — one sets a series aside, not an S3E7.
    """
    field = container_field(subject)
    entry = TvWatchlist.objects.live().filter(user=user, **{field: subject}).first()
    if entry is None:
        # Putting it back after taking it off is a second gesture, so it is a
        # second row: the first one stays where it is, marked and dated, because
        # it is what the member's history and everybody's timeline still show.
        entry = TvWatchlist.objects.create(
            user=user, visibility=default_for(user), **{field: subject}
        )
    return entry


def clear_watchlist(user, subject, *, forget=False):
    """Take a show or a season off ``user``'s watchlist.

    Two ways off, and the difference is whether anything was really said. A slip
    caught inside the correction window takes its note down with it. Past that,
    changing one's mind is not a reason to reach into everybody else's server and
    unsay something that was true when it was said — so the row is marked, kept,
    and goes on being the member's history. ``forget`` is the member asking for
    the note to go anyway, which is theirs to ask.
    """
    field = container_field(subject)
    for entry in TvWatchlist.objects.live().filter(user=user, **{field: subject}):
        retract(entry, forget=forget)
