"""Series viewings written for a test the way the services write them: rows, then what was said.

A row written straight to the table publishes nothing, as it does in the code; a
test about what an entry publishes writes it through these, which say what
happened to :mod:`tv.services.publishing`.
"""

from __future__ import annotations

from moviebuff.viewing_dates import Precision, is_news
from tv.models import TvWatch
from tv.services.notes import said
from tv.services.publishing import watch_taken_back, watch_written


def logged_watch(*, sent=None, **fields) -> TvWatch:
    """Write a viewing and publish it; ``sent`` defaults to what its date says."""
    watch = TvWatch.objects.create(**fields)
    if sent is None:
        sent = is_news(watch.watched_date, watch.watched_precision or Precision.DAY)
    watch_written(watch, was=None, sent=sent)
    watch.refresh_from_db()
    return watch


def rewritten(watch: TvWatch, **changes) -> TvWatch:
    """Change a viewing's fields and publish what its note says now."""
    before = said(watch)
    for field, value in changes.items():
        setattr(watch, field, value)
    watch.save()
    watch_written(watch, was=before, sent=is_news(watch.watched_date, watch.watched_precision))
    return watch


def destroyed(*watches) -> None:
    """Destroy viewings, as a slip taken back is, and withdraw what they published."""
    for watch in watches:
        watch.delete()
        watch_taken_back(watch, destroyed=True)
