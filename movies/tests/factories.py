"""Film entries written for a test the way the site writes them: rows, then what was said.

A row written straight to the table publishes nothing; these tell :mod:`movies.publishing`.
"""

from __future__ import annotations

from moviebuff.viewing_dates import Precision, is_news
from movies.models import Watched, Watchlist
from movies.publishing import (
    publish_viewing,
    publish_watchlist_line,
    said,
    viewing_taken_back,
)


def logged(user, movie, *, sent=None, **fields) -> Watched:
    entry = Watched.objects.create(user=user, movie=movie, **fields)
    if sent is None:
        sent = is_news(entry.watched_date, entry.watched_precision or Precision.DAY)
    publish_viewing(entry, sent=sent)
    entry.refresh_from_db()
    return entry


def corrected(entry: Watched, **changes) -> Watched:
    before = said(entry)
    for field, value in changes.items():
        setattr(entry, field, value)
    entry.save()
    if said(entry) != before:
        publish_viewing(entry, sent=is_news(entry.watched_date, entry.watched_precision))
    return entry


def destroyed(entry: Watched) -> None:
    entry.delete()
    viewing_taken_back(entry, destroyed=True)


def shelved(user, movie, *, sent=True, **fields) -> Watchlist:
    entry = Watchlist.objects.create(user=user, movie=movie, **fields)
    publish_watchlist_line(entry, sent=sent)
    return entry
