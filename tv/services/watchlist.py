from __future__ import annotations

from moviebuff.viewings import SOURCE_MANUAL
from moviebuff.watchlists import shelve, unshelve

from ..models import TvWatchlist, container_field
from .notes import publish_watchlist_line, watchlist_line_taken_back


def set_watchlist(user, subject, *, source=SOURCE_MANUAL, sent=True):
    """Put a show or a season on ``user``'s watchlist: the intention axis.

    An episode is refused by :func:`~tv.models.container_field`. ``sent``: news to followers.
    """
    entry, written = shelve(TvWatchlist, user, source=source, **{container_field(subject): subject})
    if written:
        publish_watchlist_line(entry, sent=sent)
    return entry


def clear_watchlist(user, subject, *, forget=False):
    """Take a show or a season off ``user``'s watchlist (see :mod:`moviebuff.watchlists`)."""
    for entry, destroyed in unshelve(
        TvWatchlist, user, forget=forget, **{container_field(subject): subject}
    ):
        watchlist_line_taken_back(entry, destroyed=destroyed)
