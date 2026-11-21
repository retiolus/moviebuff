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

from django.db import models
from django.utils.translation import gettext_lazy as _

from moviebuff.viewing_dates import OLDEST_FIRST, recency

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


# Said when a correction is saved exactly as it stood: nothing is written or posted.
NOTHING_CHANGED = _("Nothing changed.")


class NotOutYet(Exception):
    """A viewing or a grade claimed on a title the catalogue has not released."""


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
