"""What a viewing is, for a film and for a series alike: chiefly, where it came from.

A different question from :mod:`moviebuff.catalogues`, which is about where a
*title* is catalogued. This is about where a *viewing* came from: the member typing
it in, a media server that scrobbled it, a list they exported from somewhere
else. The two are spelled alike and mean nothing alike, which is why they are
kept in separate modules with separate words.

One list rather than one per app, because a viewing imported from a Letterboxd
export is the same kind of fact whether it names a film or a series, and two
lists that happen to agree are how a source ends up recorded under one name in
one table and another name in the other. Each member connects their own account;
the maintainer's homelab is never a source.
"""

import datetime

from django.contrib.auth import get_user_model
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from moviebuff.viewing_dates import (
    OLDEST_FIRST,
    Precision,
    is_still_to_come,
    last_moment_of,
    recency,
    spelled,
    start_of,
)

# Logged by hand, here. The default, and the only one that carries no reference
# back to something outside this server.
SOURCE_MANUAL = "manual"
# Media servers and trackers. Jellyfin is wired — a member connects their own
# server in Settings and it posts what they watch to :mod:`connections` — and the
# rest are the names the next one would take.
SOURCE_TRAKT = "trakt"
SOURCE_PLEX = "plex"
SOURCE_JELLYFIN = "jellyfin"
SOURCE_EMBY = "emby"
SOURCE_SIMKL = "simkl"
# Read out of a file a member exported from another service and uploaded here.
SOURCE_LETTERBOXD = "letterboxd"
SOURCE_MAL = "mal"

SOURCE_CHOICES = [
    (SOURCE_MANUAL, _("Logged here")),
    (SOURCE_TRAKT, "Trakt"),
    (SOURCE_PLEX, "Plex"),
    (SOURCE_JELLYFIN, "Jellyfin"),
    (SOURCE_EMBY, "Emby"),
    (SOURCE_SIMKL, "Simkl"),
    (SOURCE_LETTERBOXD, "Letterboxd"),
    (SOURCE_MAL, "MyAnimeList"),
]

# The widest of the values above. A column narrower than this silently truncates
# a source into one that means something else.
SOURCE_MAX_LENGTH = 10


def source_field() -> models.CharField:
    """The column an entry keeps where it came from in."""
    return models.CharField(
        max_length=SOURCE_MAX_LENGTH, choices=SOURCE_CHOICES, default=SOURCE_MANUAL
    )


# Said after a correction that changed who may read a viewing: its post is
# withdrawn and published anew, and what it had collected stays with the old one.
POSTED_AGAIN = _(
    "Posted again for its new readers: replies and reactions to the old post are gone."
)


NOTHING_CHANGED = _("Nothing changed.")


def one_gesture_at_a_time(user) -> None:
    """Hold ``user``'s account row until the transaction ends: two presses run in turn."""
    get_user_model().objects.select_for_update(no_key=True).filter(pk=user.pk).first()


class NotOutYet(Exception):
    """A viewing or a grade claimed on a title the catalogue has not released."""


class BeforeTheFirst(Exception):
    """A rewatch dated before the member's first viewing of the title, held in ``first``."""

    def __init__(self, first):
        super().__init__(first)
        self.first = first


def before_the_first(refused: BeforeTheFirst) -> str:
    """The message refusing a rewatch dated before the first viewing."""
    first = refused.first
    return _("Your first viewing is dated %(day)s: change that one instead.") % {
        "day": spelled(first.watched_date, first.watched_precision)
    }


def same_day_as(viewings, moment, precision):
    """The viewing a new one dated ``moment`` would repeat, if any; an undated one repeats any."""
    if moment is None or precision == Precision.UNKNOWN:
        return viewings.order_by(*OLDEST_FIRST).first()
    if precision != Precision.DAY:
        return None
    day = start_of(timezone.localdate(moment), Precision.DAY)
    return viewings.filter(
        watched_precision=Precision.DAY,
        watched_date__gte=day,
        watched_date__lt=day + datetime.timedelta(days=1),
    ).first()


def undated_among(viewings):
    """The first viewing with no date, if any."""
    return viewings.filter(watched_date__isnull=True).order_by("pk").first()


class Held(models.TextChoices):
    """Why a source's viewing or grade waits for the member instead of being written."""

    NOT_OUT = "not_out", _("Not out yet here.")
    TO_COME = "to_come", _("Dated on a day still to come.")
    TAKEN_BACK = "taken_back", _("You took this viewing off your account.")
    REWATCH = "rewatch", _("Already watched here: a rewatch?")
    GRADE_ONLY = "grade_only", _("Rated there, never logged here.")


def is_to_come(moment, precision) -> bool:
    """Whether a source's date has not begun yet."""
    return (
        moment is not None
        and precision != Precision.UNKNOWN
        and is_still_to_come(timezone.localdate(moment), precision)
    )


def taken_back_that_day(removals, viewings, moment, precision) -> bool:
    """Whether the member took back a viewing of the title that day, and has none of it now.

    ``removals`` and ``viewings`` are the title's trace and live viewings; undated matches any day.
    """
    if same_day_as(viewings, moment, precision) is not None:
        return False
    if moment is None or precision == Precision.UNKNOWN:
        return removals.exists()
    return removals.filter(watched_date__isnull=True).exists() or (
        precision == Precision.DAY
        and same_day_as(removals.exclude(watched_date__isnull=True), moment, precision) is not None
    )


def refuse_before_the_first(entry, stored, moment, precision, others) -> None:
    """Raise :class:`BeforeTheFirst` for a rewatch dated before the first viewing.

    A month or a year is before it only if all of it is; the first viewing itself may move.
    """
    first = others.filter(watched_date__isnull=False).order_by(*OLDEST_FIRST).first()
    if first is None or moment is None:
        return
    latest = last_moment_of(moment, precision)
    if timezone.localdate(latest) >= timezone.localdate(first.watched_date):
        return
    if entry.pk is None or (stored is not None and stored >= first.watched_date):
        raise BeforeTheFirst(first)


def grade_holder(viewings):
    """The viewing that holds a title's one rating and one review: its first still standing.

    A rewatch adds a day to a member's diary, never a second opinion of the same
    title. ``viewings`` are one member's live viewings of one title. A grade already
    held elsewhere — an earlier viewing written since by an import, a first viewing
    moved later by a correction — keeps its viewing, so that nothing lands a second
    grade beside it.
    """
    ordered = viewings.order_by(*OLDEST_FIRST)
    return ordered.exclude(rating__isnull=True, review="").first() or ordered.first()


# A rating, a review and its spoiler warning: what a viewing holding no grade carries.
BARE = (None, "", False)


def beside_the_grade_holder(entry, watched_date, others):
    """Return the viewing holding the title's grade beside ``entry``, and whether ``entry`` will.

    ``entry`` is a viewing being written, about to be dated ``watched_date``;
    ``others`` are the member's other live viewings of the same title. Whichever of
    ``entry`` and the first of ``others`` comes first holds the grade, in the order
    :data:`~moviebuff.viewing_dates.OLDEST_FIRST` reads: undated first, then by day,
    then by when the row was written.
    """
    holder = grade_holder(others)
    if holder is None:
        return None, True

    def place(day, pk):
        return (day is not None, recency(day), pk or float("inf"))

    return holder, place(watched_date, entry.pk) < place(holder.watched_date, holder.pk)


def regrade(viewing, grade) -> bool:
    """Give ``viewing`` this rating, review and spoiler warning, unless it has them already.

    Returns whether it did, for the caller to publish what the viewing says now.
    """
    if (viewing.rating, viewing.review, viewing.spoiler) == grade:
        return False
    viewing.rating, viewing.review, viewing.spoiler = grade
    viewing.save()
    return True


def review_written(review: str, before: tuple | None) -> bool:
    """Whether ``review`` is words written now, over the review at ``before[1]`` of a ``said``."""
    return bool(review) and (before is None or before[1] != review)
