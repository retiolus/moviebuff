"""Keeping the dates a release calendar reads from going stale.

Everything else in this catalogue is fetched because somebody opened a page.
That is exactly wrong for a calendar: its whole subject is a date on a title
nobody has opened — a film sitting on a watchlist since March, an episode three
weeks out — and the moment that date matters is before anybody thinks to look.

So this walks the *shelves* rather than the catalogue. A title nobody has put
anywhere is never asked about, however out of date it is, and a title on
somebody's shelf is asked about on a schedule that tightens as its date
approaches. It never runs inside a request: a command the operator schedules,
or a task queued behind whoever opened the page.
"""

from __future__ import annotations

import datetime

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from connectors.tmdb_connector import TMDbConnector
from moviebuff.logs import log_evt
from movies.models import Movie
from movies.services import refresh_movie
from tv.models import TvShow
from tv.services.catalogue import refresh_show_calendar

# What counts as a date about to arrive. Inside this window a title is asked
# about often, because a date a month out is a date that still moves; outside
# it, rarely, because a film announced for 2028 will be announced for 2028
# again next week.
NEAR_DAYS = 30
NEAR_TTL = datetime.timedelta(hours=12)
FAR_TTL = datetime.timedelta(days=7)

# What opening the calendar is allowed to cost, and how often. Twenty titles is
# a few seconds of a worker's time; half an hour is long enough that reloading
# the page, or opening it on a phone and then on a laptop, queues nothing more.
WARM_ON_OPEN = 20
WARM_COOLDOWN = 30 * 60
_COOLDOWN_KEY = "calendar:warm:{pk}"


def due_films(limit, *, user=None, today=None):
    """Films on somebody's shelf whose dates are worth asking about again.

    The ones with a date about to arrive first, then everything else oldest
    check first, so a run cut short by ``limit`` spent its budget on what was
    about to be wrong rather than on 2028.
    """
    today = today or timezone.localdate()
    soon = today + datetime.timedelta(days=NEAR_DAYS)
    now = timezone.now()
    shelved = Movie.objects.exclude(tmdb_id=None).filter(_on_a_film_shelf(user)).distinct()
    near = shelved.filter(
        Q(release_date__range=(today, soon))
        | Q(digital_release_date__range=(today, soon))
        | Q(physical_release_date__range=(today, soon)),
        _unchecked_since(now - NEAR_TTL),
    )
    far = shelved.filter(_unchecked_since(now - FAR_TTL))
    return _oldest_first(near, far, limit)


def due_shows(limit, *, user=None, today=None):
    """Series on somebody's shelf whose announced episodes are worth re-reading."""
    today = today or timezone.localdate()
    soon = today + datetime.timedelta(days=NEAR_DAYS)
    now = timezone.now()
    shelved = TvShow.objects.exclude(tmdb_id=None).filter(_on_a_show_shelf(user)).distinct()
    near = shelved.filter(
        Q(next_air_date__range=(today, soon)) | Q(seasons__episodes__air_date__range=(today, soon)),
        _unchecked_since(now - NEAR_TTL),
    )
    far = shelved.filter(_unchecked_since(now - FAR_TTL))
    return _oldest_first(near, far, limit)


def _unchecked_since(cutoff):
    """Never asked about, or not since ``cutoff``."""
    return Q(calendar_checked_at__isnull=True) | Q(calendar_checked_at__lt=cutoff)


def _on_a_film_shelf(user):
    """Anywhere a member has put a film, watched or meant to be.

    Each side asks for a row that exists *and* was not taken back, in one
    clause: an outer join with nothing on the other end hands back a null
    ``removed_at``, which reads as "not retracted" and would put the whole
    catalogue on somebody's shelf.
    """
    if user is None:
        return Q(watched__removed_at__isnull=True, watched__isnull=False) | Q(
            watchlist__removed_at__isnull=True, watchlist__isnull=False
        )
    return Q(watched__removed_at__isnull=True, watched__user=user) | Q(
        watchlist__removed_at__isnull=True, watchlist__user=user
    )


def _on_a_show_shelf(user):
    """Anywhere a member has put a series, at the show level or a season's.

    Both axes, and both levels of each: somebody tracking one season of a series
    is watching that series, and its next episode belongs on their calendar.
    """
    rows = (
        "progress_entries",
        "seasons__progress_entries",
        "watchlist_entries",
        "seasons__watchlist_entries",
    )
    asked = Q()
    for row in rows:
        # Both halves in one clause, so they are asked of the same row — see
        # :func:`_on_a_film_shelf` for what the other reading costs.
        held = {f"{row}__removed_at__isnull": True}
        held[f"{row}__user" if user is not None else f"{row}__isnull"] = (
            user if user is not None else False
        )
        asked |= Q(**held)
    return asked


def _oldest_first(near, far, limit):
    """The near queue drained first, then the far one, to ``limit`` rows in all.

    What the second queue has already yielded is excluded before it is sliced,
    never after: every near title is also a far one, so dropping the duplicates
    from the slice would silently spend a run's budget on rows it then threw
    away, and a limit of fifty would fetch one film.
    """
    order = F("calendar_checked_at").asc(nulls_first=True)
    picked, taken = [], []
    for rows in (near, far):
        room = limit - len(picked)
        if room <= 0:
            break
        for row in rows.exclude(pk__in=taken).order_by(order, "pk")[:room]:
            taken.append(row.pk)
            picked.append(row)
    return picked


def warm(*, limit, user=None, connector=None, today=None):
    """Ask TMDB about the titles whose dates are due, and say what happened.

    One connector for the whole run: ``tmdbsimple`` keeps its key and its
    timeouts as module globals that :class:`TMDbConnector` writes on
    construction, so one per title would be process-wide churn for nothing.

    A title TMDB will not answer for is left unstamped rather than marked as
    checked, so the next run picks it up again instead of writing off a date
    because a third party was down for a minute.
    """
    connector = connector or TMDbConnector(api_key=settings.TMDB_API_KEY)
    read = {"films": 0, "shows": 0, "seasons": 0, "failed": 0}
    films = due_films(limit, user=user, today=today)
    for movie in films:
        before = movie.last_updated
        refresh_movie(movie, connector=connector, force=True)
        movie.refresh_from_db()
        if movie.last_updated == before:
            read["failed"] += 1
            continue
        _stamp(Movie, movie.pk)
        read["films"] += 1
    for show in due_shows(limit - len(films), user=user, today=today):
        seasons = refresh_show_calendar(show, connector=connector, today=today)
        if not seasons:
            read["failed"] += 1
            continue
        _stamp(TvShow, show.pk)
        read["shows"] += 1
        read["seasons"] += seasons
    return read


def _stamp(model, pk):
    """Record that this title has just been asked about.

    Written straight to the column rather than through the instance: a series'
    ``updated_at`` is ``auto_now``, and saving the row to say it was checked
    would say it had changed.
    """
    model.objects.filter(pk=pk).update(calendar_checked_at=timezone.now())


def queue_warm(user) -> bool:
    """Ask, behind the reader, about the dates their calendar just drew.

    The whole of what a request cycle does. One cache write and no queries, no
    remote call, and nothing the page waits on — a page that fetches from TMDB
    is a page that waits on TMDB, which AGENTS forbids and a reader would feel.

    Queued after the commit rather than during it, so nothing is asked for on
    behalf of a transaction that then rolls back. Says whether it queued one.
    """
    if not getattr(user, "pk", None):
        return False
    if not cache.add(_COOLDOWN_KEY.format(pk=user.pk), 1, WARM_COOLDOWN):
        return False
    transaction.on_commit(lambda: _enqueue(user.pk))
    return True


def _enqueue(user_id) -> None:
    """Hand the pass to the broker, or say in the log that there was none.

    Nothing here runs on a worker yet: without ``ATOMIC_REQUESTS`` the callback
    fires inline, still inside the request, so a broker that is down would raise
    out of a page whose only crime was being opened. A calendar a few hours
    stale is the right price for that; a bare 500 is not.

    The cooldown is lifted again when the hand-off failed, or half an hour of a
    reader's reloading would be suppressed on the strength of a pass that was
    never queued.
    """
    from moviebuff.tasks import warm_calendar_for

    try:
        warm_calendar_for.delay(user_id, WARM_ON_OPEN)
    except Exception as exc:  # pragma: no cover - broker outage
        cache.delete(_COOLDOWN_KEY.format(pk=user_id))
        log_evt("calendar.warm.enqueue.failed", error_class=type(exc).__name__, error_msg=str(exc))
