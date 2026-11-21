"""What a member does with a film: every gesture on their entries, in one place.

Each gesture is one function, whoever makes it — the site's views today, a media
server or an import as they move over — so a rule written here holds on every path.
Where an entry came from is recorded on it. Publishing still happens on the rows
being written (see :mod:`movies.signals`); these functions write the rows exactly
as the views used to.
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from moviebuff.shelf_rows import retract
from moviebuff.viewing_dates import written_as
from moviebuff.viewings import (
    BARE,
    SOURCE_MANUAL,
    NotOutYet,
    beside_the_grade_holder,
    regrade,
)
from moviebuff.visibility import default_for
from moviebuff.watchlists import shelve, unshelve

from .models import Watched, WatchedRemoval, Watchlist
from .selectors import has_come_out


def watch_today(user, movie, *, source=SOURCE_MANUAL):
    """Log ``movie`` as seen today, unless the member has a viewing of it already.

    Returns the viewing written, or ``None`` when there was one: a second press of
    the same button is not a rewatch.
    """
    if Watched.objects.filter(user=user, movie=movie).exists():
        return None
    if not has_come_out(movie):
        raise NotOutYet
    return Watched.objects.create(
        user=user,
        movie=movie,
        watched_date=timezone.now(),
        visibility=default_for(user),
        source=source,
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
):
    """Write a new viewing of a film, or correct one the member already has.

    ``entry`` is the viewing being written: a new, unsaved row naming the film, or
    one of the member's own. The film's one rating and one review belong to its
    first viewing still standing (:func:`moviebuff.viewings.grade_holder`), so a
    grade given on a rewatch is written there, and the rewatch keeps only its day.
    """
    if entry.pk is None and not has_come_out(entry.movie):
        raise NotOutYet
    with transaction.atomic():
        others = Watched.objects.filter(user=user, movie=entry.movie)
        if entry.pk is not None:
            others = others.exclude(pk=entry.pk)
        holder, holds_the_grade = beside_the_grade_holder(entry, watched_date, others)
        grade = (rating, review, spoiler)
        entry.watched_date, entry.watched_precision = watched_date, watched_precision
        entry.visibility = visibility
        entry.rating, entry.review, entry.spoiler = grade if holds_the_grade else BARE
        with written_as(
            watched_date, watched_precision, published=entry.activity, announce=announce
        ):
            entry.save()
        if holder is not None:
            regrade(holder, BARE if holds_the_grade else grade)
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
        retract(entry, forget=forget)


def unlog_movie(user, movie, *, forget=False):
    """Take every viewing of ``movie`` out of ``user``'s diary; see :func:`remove_viewing`."""
    for entry in Watched.objects.filter(user=user, movie=movie):
        remove_viewing(entry, forget=forget)


def shelve_movie(user, movie, *, source=SOURCE_MANUAL):
    """Put ``movie`` on ``user``'s watchlist; see :func:`moviebuff.watchlists.shelve`."""
    return shelve(Watchlist, user, source=source, movie=movie)


def unshelve_movie(user, movie, *, forget=False):
    """Take ``movie`` off ``user``'s watchlist; see :func:`moviebuff.watchlists.unshelve`."""
    unshelve(Watchlist, user, forget=forget, movie=movie)
