"""What a member does with a film: every gesture on their entries, in one place.

Each gesture is one function, whoever makes it, and tells the publisher what it did.
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from moviebuff.shelf_rows import retract
from moviebuff.time_zones import active_zone_name
from moviebuff.viewing_dates import Precision, date_of, is_news, redated
from moviebuff.viewings import (
    BARE,
    NotOutYet,
    beside_the_grade_holder,
    given_grade,
    grade_holder,
    grade_of,
    graded_at,
    one_gesture_at_a_time,
    refuse_before_the_first,
    regrade,
    review_written,
    same_day_as,
    undated_among,
)
from moviebuff.visibility import default_for
from moviebuff.watchlists import shelve, take_off_after, unshelve

from .models import Watched, WatchedRemoval, Watchlist
from .publishing import (
    publish_viewing,
    publish_watchlist_line,
    said,
    viewing_taken_back,
    watchlist_line_taken_back,
)
from .selectors import may_be_logged


def watch_today(user, movie):
    """Log ``movie`` as seen now; ``None`` when a viewing of today exists."""
    entry = Watched(user=user, movie=movie)
    return log_viewing(
        user,
        entry,
        watched_date=timezone.now(),
        watched_precision=Precision.DAY,
        rating=None,
        review="",
        spoiler=False,
        visibility=default_for(user),
        rewatch=True,
    )


def log_viewing(
    user,
    entry,
    *,
    watched_date,
    watched_precision,
    rating,
    review,
    spoiler,
    visibility,
    watched_zone="",
    language="",
    announce=False,
    imported=False,
    rewatch=False,
):
    """Write a new viewing of a film, or correct one; ``None`` when nothing changed.

    The grade stays on the first viewing; ``imported`` sends nothing and may write an earlier one.
    A new viewing dates an undated one, unless it is a ``rewatch``. ``watched_zone`` is the one the
    date was given in, by default the one days are counted in.
    """
    watched_zone = watched_zone or active_zone_name()
    dated_now = False
    with transaction.atomic():
        one_gesture_at_a_time(user)
        viewings = Watched.objects.filter(user=user, movie=entry.movie)
        if entry.pk is None:
            if same_day_as(viewings, watched_date, watched_precision) is not None:
                return None
            if not may_be_logged(entry.movie):
                raise NotOutYet
            undated = None if rewatch else undated_among(viewings)
            if undated is not None:
                entry, dated_now = undated, is_news(watched_date, watched_precision)
                visibility = undated.visibility
        # Read from the database: a bound form has already written onto ``entry``.
        stored = Watched.all_viewings.get(pk=entry.pk) if entry.pk is not None else None
        before = said(stored) if stored is not None else None
        others = viewings.exclude(pk=entry.pk) if entry.pk is not None else viewings
        if not imported:
            refuse_before_the_first(
                entry,
                stored.watched_date if stored else None,
                watched_date,
                watched_precision,
                watched_zone,
                others,
            )
        holder, holds_the_grade = beside_the_grade_holder(entry, watched_date, others)
        given = given_grade(grade_holder(viewings))
        grade = (rating, review, spoiler, language if review else "")
        if (stored is None or dated_now) and grade == BARE:
            grade = given[0]
        at = graded_at(grade, given, imported=imported)
        entry.watched_date, entry.watched_precision = watched_date, watched_precision
        entry.watched_zone = watched_zone
        entry.visibility = visibility
        entry.rating, entry.review, entry.spoiler, entry.language = (
            grade if holds_the_grade else BARE
        )
        entry.graded_at = at if holds_the_grade else None
        held_grade = BARE if holds_the_grade else grade
        if (
            before is not None
            and said(entry) == before
            and (holder is None or grade_of(holder) == held_grade)
        ):
            return None
        entry.save()
        sent = is_news(watched_date, watched_precision, announce=announce, review=entry.review)
        if said(entry) != before:
            publish_viewing(
                entry,
                sent=sent and not imported,
                news=not imported and (dated_now or review_written(entry.review, before)),
                quiet=imported,
            )
        held = said(holder) if holder is not None else None
        if holder is not None and regrade(holder, held_grade, None if holds_the_grade else at):
            publish_viewing(
                holder,
                sent=is_news(holder.watched_date, holder.watched_precision),
                news=not imported and review_written(holder.review, held),
                quiet=imported,
            )
        was = date_of(stored) if stored is not None else None
        if not imported and redated(was, date_of(entry)):
            _off_the_watchlist(entry)
    return entry


def _off_the_watchlist(viewing) -> None:
    """Take the film off the watchlist entries this viewing answers."""
    entries = Watchlist.objects.filter(user=viewing.user, movie_id=viewing.movie_id)
    for entry in take_off_after(entries, viewing, note=viewing.activity):
        watchlist_line_taken_back(entry, destroyed=False)


def remove_viewing(entry, *, forget=False):
    """Take one viewing out of the diary, and remember it was taken back.

    By :func:`moviebuff.shelf_rows.retract`: a slip of the last hour goes with its note.
    """
    with transaction.atomic():
        WatchedRemoval.objects.create(
            user=entry.user,
            movie=entry.movie,
            watched_date=entry.watched_date,
            watched_precision=entry.watched_precision,
            watched_zone=entry.watched_zone,
            source=entry.source,
        )
        viewing_taken_back(entry, destroyed=retract(entry, forget=forget))


def shelve_movie(user, movie):
    """Put ``movie`` on ``user``'s watchlist; see :func:`moviebuff.watchlists.shelve`."""
    with transaction.atomic():
        entry, written = shelve(Watchlist, user, movie=movie)
        if written:
            publish_watchlist_line(entry, sent=True)
    return entry


def unshelve_movie(user, movie, *, forget=False):
    """Take ``movie`` off ``user``'s watchlist; see :func:`moviebuff.watchlists.unshelve`."""
    for entry, destroyed in unshelve(Watchlist, user, forget=forget, movie=movie):
        watchlist_line_taken_back(entry, destroyed=destroyed)
