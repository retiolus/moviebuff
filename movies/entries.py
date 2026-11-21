"""What a member does with a film: every gesture on their entries, in one place.

Each gesture is one function, whoever makes it — the site's views today, a media
server or an import as they move over — so a rule written here holds on every path.
Where an entry came from is recorded on it, and each gesture tells the publisher
(:mod:`movies.publishing`) what it did.
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from moviebuff.shelf_rows import retract
from moviebuff.viewing_dates import Precision, is_news
from moviebuff.viewings import (
    BARE,
    SOURCE_MANUAL,
    NotOutYet,
    beside_the_grade_holder,
    grade_holder,
    one_gesture_at_a_time,
    refuse_before_the_first,
    regrade,
    same_day_as,
    undated_among,
)
from moviebuff.visibility import default_for
from moviebuff.watchlists import shelve, unshelve

from .models import Watched, WatchedRemoval, Watchlist
from .publishing import (
    publish_viewing,
    publish_watchlist_line,
    review_written,
    said,
    viewing_taken_back,
    watchlist_line_taken_back,
)
from .selectors import has_come_out


def watch_today(user, movie, *, source=SOURCE_MANUAL):
    """Log ``movie`` as seen now; ``None`` when a viewing of today exists."""
    entry = Watched(user=user, movie=movie, source=source)
    return log_viewing(
        user,
        entry,
        watched_date=timezone.now(),
        watched_precision=Precision.DAY,
        rating=None,
        review="",
        spoiler=False,
        visibility=default_for(user),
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
    announce=False,
    imported=False,
):
    """Write a new viewing of a film, or correct one; ``None`` when nothing changed.

    The grade stays on the first viewing; ``imported`` sends nothing and may write an earlier one.
    """
    dated_now = False
    with transaction.atomic():
        one_gesture_at_a_time(user)
        viewings = Watched.objects.filter(user=user, movie=entry.movie)
        if entry.pk is None:
            if same_day_as(viewings, watched_date, watched_precision) is not None:
                return None
            if not has_come_out(entry.movie):
                raise NotOutYet
            undated = undated_among(viewings)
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
                others,
            )
        holder, holds_the_grade = beside_the_grade_holder(entry, watched_date, others)
        grade = (rating, review, spoiler)
        if (stored is None or dated_now) and grade == BARE:
            current = grade_holder(viewings)
            grade = (current.rating, current.review, current.spoiler) if current else BARE
        entry.watched_date, entry.watched_precision = watched_date, watched_precision
        entry.visibility = visibility
        entry.rating, entry.review, entry.spoiler = grade if holds_the_grade else BARE
        held_grade = BARE if holds_the_grade else grade
        if (
            before is not None
            and said(entry) == before
            and (holder is None or (holder.rating, holder.review, holder.spoiler) == held_grade)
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
        if holder is not None and regrade(holder, held_grade):
            publish_viewing(
                holder,
                sent=is_news(holder.watched_date, holder.watched_precision),
                news=not imported and review_written(holder.review, held),
                quiet=imported,
            )
    return entry


def remove_viewing(entry, *, forget=False):
    """Take one viewing out of the member's diary, and remember it was taken back.

    By the shelf rule (:func:`moviebuff.shelf_rows.retract`): a slip of the last
    hour is destroyed with its note, an older one stops counting and keeps its note
    published, unless ``forget`` asks for the note to go anyway. Either way the film,
    the day and where the viewing came from are kept, for whatever sends it again
    to find.
    """
    with transaction.atomic():
        WatchedRemoval.objects.create(
            user=entry.user,
            movie=entry.movie,
            watched_date=entry.watched_date,
            watched_precision=entry.watched_precision,
            source=entry.source,
        )
        viewing_taken_back(entry, destroyed=retract(entry, forget=forget))


def unlog_movie(user, movie, *, forget=False):
    """Take every viewing of ``movie`` out of ``user``'s diary; see :func:`remove_viewing`."""
    for entry in Watched.objects.filter(user=user, movie=movie):
        remove_viewing(entry, forget=forget)


def shelve_movie(user, movie, *, source=SOURCE_MANUAL):
    """Put ``movie`` on ``user``'s watchlist; see :func:`moviebuff.watchlists.shelve`."""
    with transaction.atomic():
        entry, written = shelve(Watchlist, user, source=source, movie=movie)
        if written:
            publish_watchlist_line(entry, sent=True)
    return entry


def unshelve_movie(user, movie, *, forget=False):
    """Take ``movie`` off ``user``'s watchlist; see :func:`moviebuff.watchlists.unshelve`."""
    for entry, destroyed in unshelve(Watchlist, user, forget=forget, movie=movie):
        watchlist_line_taken_back(entry, destroyed=destroyed)
