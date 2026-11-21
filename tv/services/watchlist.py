from __future__ import annotations

from moviebuff.viewings import SOURCE_MANUAL
from moviebuff.watchlists import shelve, unshelve

from ..models import TvWatchlist, container_field


def set_watchlist(user, subject, *, source=SOURCE_MANUAL):
    """Put a show or a season on ``user``'s watchlist — the intention axis.

    Independent of how far they have got: a series watched to the end can be set
    aside again to be rewatched, which is exactly what one column holding both
    could never say. An episode is refused by :func:`~tv.models.container_field` —
    one sets a series aside, not an S3E7.
    """
    return shelve(TvWatchlist, user, source=source, **{container_field(subject): subject})


def clear_watchlist(user, subject, *, forget=False):
    """Take a show or a season off ``user``'s watchlist (see :mod:`moviebuff.watchlists`)."""
    unshelve(TvWatchlist, user, forget=forget, **{container_field(subject): subject})
