"""Film entries written for a test the way the site writes them: rows, then what was said.

A row written straight to the table publishes nothing, as it does in the code; a
test about what a member's entry publishes writes it through these, which say
what happened to :mod:`movies.publishing`.
"""

from __future__ import annotations

from moviebuff.viewing_dates import Precision, is_news
from movies.models import Watched, Watchlist
from movies.publishing import (
    publish_viewing,
    publish_watchlist_line,
    said,
    viewing_taken_back,
    watchlist_line_taken_back,
)


def logged(user, movie, *, sent=None, **fields) -> Watched:
    """Write a viewing and publish it; ``sent`` defaults to what its date says."""
    entry = Watched.objects.create(user=user, movie=movie, **fields)
    if sent is None:
        sent = is_news(entry.watched_date, entry.watched_precision or Precision.DAY)
    publish_viewing(entry, sent=sent)
    entry.refresh_from_db()
    return entry


def corrected(entry: Watched, **changes) -> Watched:
    """Change a viewing's fields and publish what its note says now, if anything moved."""
    before = said(entry)
    for field, value in changes.items():
        setattr(entry, field, value)
    entry.save()
    if said(entry) != before:
        publish_viewing(entry, sent=is_news(entry.watched_date, entry.watched_precision))
    return entry


def destroyed(entry: Watched) -> None:
    """Destroy a viewing, as a slip taken back is, and withdraw its note."""
    entry.delete()
    viewing_taken_back(entry, destroyed=True)


def shelved(user, movie, *, sent=True, **fields) -> Watchlist:
    """Put a film on the watchlist and publish the line."""
    entry = Watchlist.objects.create(user=user, movie=movie, **fields)
    publish_watchlist_line(entry, sent=sent)
    return entry


def unshelved(entry: Watchlist) -> None:
    """Destroy a watchlist line, as a slip taken back is, and withdraw its note."""
    entry.delete()
    watchlist_line_taken_back(entry, destroyed=True)
