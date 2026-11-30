from __future__ import annotations

from django.db.models import Q

from moviebuff.viewings import SOURCE_MANUAL
from moviebuff.watchlists import shelve, take_off_after, unshelve

from ..models import TvSeason, TvShow, TvWatch, TvWatchlist, container_field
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


def clear_watchlist_after(watch: TvWatch) -> None:
    """Take off the watchlist the series and the seasons this viewing has started.

    Call once its note is written: an episode's is filed under its season, which alone goes quietly.
    """
    user, subject = watch.user, watch.subject
    if isinstance(subject, TvShow):
        filed = Q(show=subject)
        under_way = TvWatch.objects.filter(user=user, episode__season__show=subject)
        started = filed | Q(season__in=under_way.values("episode__season"))
    else:
        season = subject if isinstance(subject, TvSeason) else subject.season
        filed = Q(season=season)
        started = filed | Q(show=season.show_id)
    row = TvWatch.all_viewings.select_related("activity", "session__activity").get(pk=watch.pk)
    note = row.activity or (row.session.activity if row.session else None)
    entries = TvWatchlist.objects.filter(started, user=user)
    for entry in take_off_after(entries, watch, note=note, filed=filed):
        watchlist_line_taken_back(entry, destroyed=False)
