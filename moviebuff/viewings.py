"""What films and series share about a viewing: its source, its grade, its review's length.

One list for both apps, or a source is recorded under two names. Not about titles.
"""

import datetime

from django.contrib.auth import get_user_model
from django.db import models
from django.utils import timezone
from django.utils.text import normalize_newlines
from django.utils.translation import gettext_lazy as _

from moviebuff.viewing_dates import (
    OLDEST_FIRST,
    Precision,
    day_in,
    is_still_to_come,
    last_moment_of,
    recency,
    spelled,
    watched_day,
)

# Logged by hand here: the default, and the only source with no reference outside this server.
SOURCE_MANUAL = "manual"
# Media servers and trackers: Jellyfin is wired (:mod:`connections`); the rest are names the next
# would take.
SOURCE_TRAKT = "trakt"
SOURCE_PLEX = "plex"
SOURCE_JELLYFIN = "jellyfin"
SOURCE_EMBY = "emby"
SOURCE_SIMKL = "simkl"
# Kept apart from Plex: each numbers the same plays its own way.
SOURCE_TAUTULLI = "tautulli"
# Read out of a file a member exported from another service.
SOURCE_LETTERBOXD = "letterboxd"
SOURCE_MAL = "mal"

SOURCE_CHOICES = [
    (SOURCE_MANUAL, _("Logged here")),
    (SOURCE_TRAKT, "Trakt"),
    (SOURCE_PLEX, "Plex"),
    (SOURCE_JELLYFIN, "Jellyfin"),
    (SOURCE_EMBY, "Emby"),
    (SOURCE_SIMKL, "Simkl"),
    (SOURCE_TAUTULLI, "Tautulli"),
    (SOURCE_LETTERBOXD, "Letterboxd"),
    (SOURCE_MAL, "MyAnimeList"),
]

# The widest value above: a narrower column silently truncates a source into another.
SOURCE_MAX_LENGTH = 10


def source_field() -> models.CharField:
    return models.CharField(
        max_length=SOURCE_MAX_LENGTH, choices=SOURCE_CHOICES, default=SOURCE_MANUAL
    )


# After a correction that changed who may read a viewing: its post is withdrawn and published anew.
POSTED_AGAIN = _(
    "Posted again for its new readers: replies and reactions to the old post are gone."
)


NOTHING_CHANGED = _("Nothing changed.")


def one_gesture_at_a_time(user) -> None:
    get_user_model().objects.select_for_update(no_key=True).filter(pk=user.pk).first()


# A press screening comes weeks before any date the catalogue knows: a title may be logged this
# long before it opens.
EARLY_SCREENINGS = datetime.timedelta(days=60)


def logging_horizon() -> datetime.date:
    """The last opening day of a title that may already be logged."""
    return timezone.localdate() + EARLY_SCREENINGS


class NotOutYet(Exception):
    """A viewing or a grade claimed on a title the catalogue does not let be logged yet."""


class BeforeTheFirst(Exception):
    def __init__(self, first):
        super().__init__(first)
        self.first = first


def before_the_first(refused: BeforeTheFirst) -> str:
    first = refused.first
    return _("Your first viewing is dated %(day)s: change that one instead.") % {
        "day": spelled(first.watched_day, first.watched_precision)
    }


def same_day_as(viewings, moment, precision):
    if moment is None or precision == Precision.UNKNOWN:
        return viewings.order_by(*OLDEST_FIRST).first()
    if precision != Precision.DAY:
        return None
    # Each row on its own day: one dated elsewhere is still the day it was given.
    return (
        viewings.alias(day=watched_day())
        .filter(watched_precision=Precision.DAY, day=timezone.localdate(moment))
        .first()
    )


def undated_among(viewings):
    return viewings.filter(watched_date__isnull=True).order_by("pk").first()


class Held(models.TextChoices):
    NOT_OUT = "not_out", _("Not out yet here.")
    TO_COME = "to_come", _("Dated on a day still to come.")
    TAKEN_BACK = "taken_back", _("You took this viewing off your account.")
    REWATCH = "rewatch", _("Already watched here: a rewatch?")
    GRADE_ONLY = "grade_only", _("Rated there, never logged here.")


def is_to_come(moment, precision) -> bool:
    return (
        moment is not None
        and precision != Precision.UNKNOWN
        and is_still_to_come(timezone.localdate(moment), precision)
    )


def taken_back_that_day(removals, viewings, moment, precision) -> bool:
    """Whether the member took back a viewing of the title that day, and has none of it now."""
    if same_day_as(viewings, moment, precision) is not None:
        return False
    if moment is None or precision == Precision.UNKNOWN:
        return removals.exists()
    return removals.filter(watched_date__isnull=True).exists() or (
        precision == Precision.DAY
        and same_day_as(removals.exclude(watched_date__isnull=True), moment, precision) is not None
    )


def refuse_before_the_first(entry, stored, moment, precision, zone, others) -> None:
    """Raise :class:`BeforeTheFirst` for a rewatch dated before the first viewing.

    A month or a year is before it only if all of it is; each is read in the zone it was dated in.
    """
    first = others.filter(watched_date__isnull=False).order_by(*OLDEST_FIRST).first()
    if first is None or moment is None:
        return
    if day_in(last_moment_of(moment, precision, zone), zone) >= first.watched_day:
        return
    if entry.pk is None or (stored is not None and stored >= first.watched_date):
        raise BeforeTheFirst(first)


def grade_holder(viewings):
    """The viewing that holds a title's one rating and one review: its first still standing.

    A grade already held elsewhere keeps its viewing, so no second grade lands beside it.
    """
    ordered = viewings.order_by(*OLDEST_FIRST)
    return ordered.exclude(rating__isnull=True, review="").first() or ordered.first()


# A rating, a review, its spoiler warning and its language: what a viewing holding no grade carries.
BARE = (None, "", False, "")


def grade_of(viewing) -> tuple:
    # A language over no words is one a form left behind: it labels nothing.
    return (
        viewing.rating,
        viewing.review,
        viewing.spoiler,
        viewing.language if viewing.review else "",
    )


def beside_the_grade_holder(entry, watched_date, others):
    """Return the viewing holding the title's grade beside ``entry``, and whether ``entry`` will.

    The earlier of ``entry`` and the first of ``others`` holds it, in ``OLDEST_FIRST`` order.
    """
    holder = grade_holder(others)
    if holder is None:
        return None, True
    return holder, _place(watched_date, entry.pk) < _place(holder.watched_date, holder.pk)


def comes_after(viewing, other) -> bool:
    """Whether ``viewing`` follows ``other`` in ``OLDEST_FIRST`` order, as a rewatch does."""
    return _place(other.watched_date, other.pk) < _place(viewing.watched_date, viewing.pk)


def _place(day, pk):
    return (day is not None, recency(day), pk or float("inf"))


def given_grade(viewing) -> tuple:
    """The grade ``viewing`` holds, and when it was given; bare for no viewing."""
    if viewing is None:
        return BARE, None
    return grade_of(viewing), viewing.graded_at


def graded_at(grade, given, *, imported=False):
    """When a title's ``grade`` was given, ``given`` being what :func:`given_grade` read before.

    An import dates no grade: it was not given here.
    """
    before, at = given
    if grade == BARE or (imported and grade != before):
        return None
    return at if grade == before else timezone.now()


def regrade(viewing, grade, at=None) -> bool:
    """Give ``viewing`` this grade (:data:`BARE`'s shape), given ``at``; say if it changed."""
    if grade_of(viewing) == grade:
        return False
    viewing.rating, viewing.review, viewing.spoiler, viewing.language = grade
    viewing.graded_at = at
    viewing.save()
    return True


def review_written(review: str, before: tuple | None) -> bool:
    return bool(review) and (before is None or before[1] != review)


# What a member writes in one review here.
REVIEW_LENGTH = 2000
# What is kept of one written elsewhere, brought by an import or a peer's note.
REVIEW_KEPT = 10_000


def kept_review(text: str) -> str:
    """Return the part of a review written elsewhere that is kept here, trimmed as a form trims."""
    return normalize_newlines(text)[:REVIEW_KEPT].strip()
