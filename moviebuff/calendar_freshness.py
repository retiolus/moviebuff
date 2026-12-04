"""Refresh the release dates of titles on somebody's shelf; never runs inside a request."""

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

# A date about to arrive still moves, so it is asked about often; a distant one rarely.
NEAR_DAYS = 30
NEAR_TTL = datetime.timedelta(hours=12)
FAR_TTL = datetime.timedelta(days=7)

# What opening the calendar may cost: twenty titles, at most once per half hour.
WARM_ON_OPEN = 20
WARM_COOLDOWN = 30 * 60
_COOLDOWN_KEY = "calendar:warm:{pk}"


def due_films(limit, *, user=None, today=None):
    """Films on somebody's shelf whose dates are worth asking about again, imminent dates first."""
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

    One clause tests both sides: an outer join's null ``removed_at`` would read as not retracted.
    """
    if user is None:
        # A guest's import is not anybody's shelf: its account is never active.
        return Q(watched__removed_at__isnull=True, watched__user__is_active=True) | Q(
            watchlist__removed_at__isnull=True, watchlist__user__is_active=True
        )
    return Q(watched__removed_at__isnull=True, watched__user=user) | Q(
        watchlist__removed_at__isnull=True, watchlist__user=user
    )


def _on_a_show_shelf(user):
    """Anywhere a member has put a series, at the show level or a season's."""
    rows = (
        "progress_entries",
        "seasons__progress_entries",
        "watchlist_entries",
        "seasons__watchlist_entries",
    )
    asked = Q()
    for row in rows:
        # Both halves in one clause so they hit the same row (see :func:`_on_a_film_shelf`).
        held = {f"{row}__removed_at__isnull": True}
        held[f"{row}__user" if user is not None else f"{row}__user__is_active"] = (
            user if user is not None else True
        )
        asked |= Q(**held)
    return asked


def _oldest_first(near, far, limit):
    """The near queue drained first, then the far one, to ``limit`` rows in all.

    The near rows are excluded before slicing: every near title is also a far one.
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

    A title TMDB fails on stays unstamped, so the next run retries it.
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
    """Record that this title has just been asked about, straight on the column.

    A series' ``updated_at`` is ``auto_now``: saving the row would say it had changed.
    """
    model.objects.filter(pk=pk).update(calendar_checked_at=timezone.now())


def queue_warm(user) -> bool:
    """Queue a pass over the dates the reader's calendar just drew; say if one was queued.

    One cache write and no remote call: a page must not wait on TMDB. Queued on commit.
    """
    if not getattr(user, "pk", None):
        return False
    if not cache.add(_COOLDOWN_KEY.format(pk=user.pk), 1, WARM_COOLDOWN):
        return False
    transaction.on_commit(lambda: _enqueue(user.pk))
    return True


def _enqueue(user_id) -> None:
    """Hand the pass to the broker, or say in the log that there was none.

    The callback may fire inline: a down broker must not 500 a page. The cooldown lifts on failure.
    """
    from moviebuff.tasks import warm_calendar_for

    try:
        warm_calendar_for.delay(user_id, WARM_ON_OPEN)
    except Exception as exc:  # pragma: no cover - broker outage
        cache.delete(_COOLDOWN_KEY.format(pk=user_id))
        log_evt("calendar.warm.enqueue.failed", error_class=type(exc).__name__, error_msg=str(exc))
