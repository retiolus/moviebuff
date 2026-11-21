from __future__ import annotations

from moviebuff.viewings import SOURCE_MANUAL
from moviebuff.watchlists import shelve, unshelve

from ..models import TvWatchlist, container_field
from .notes import publish_watchlist_line, watchlist_line_taken_back


def set_watchlist(user, subject, *, source=SOURCE_MANUAL, sent=True):
    """Put a show or a season on ``user``'s watchlist — the intention axis.

    Independent of how far they have got: a series watched to the end can be set
    aside again to be rewatched, which is exactly what one column holding both
    could never say. An episode is refused by :func:`~tv.models.container_field` —
    one sets a series aside, not an S3E7. ``sent`` is whether putting it there is
    news to the member's followers; an import's is not.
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
