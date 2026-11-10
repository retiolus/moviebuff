"""The one rule shared by every table that keeps a shelf: what a taken-back row is.

Films and series each own their shelves — :class:`movies.models.Watchlist`,
:class:`tv.models.TvWatchlist`, :class:`tv.models.TvProgress` — and all three
answer the same question the same way, so the question is written once here
rather than three times and left to drift.

A row a member takes back is marked and kept, never destroyed. What was said was
said: the note it published is out there being read, and the member's own history
is the one page that has to go on showing the gesture after the shelf has stopped
counting it. So a reader has to say which it wants, and one that forgets says so
by listing something taken off months ago.
"""

import datetime

from django.db import models
from django.utils import timezone


class ShelfQuerySet(models.QuerySet):
    """A shelf table's rows, told apart by whether the member still stands behind them."""

    def live(self):
        """Only the rows still standing: what the member is on right now."""
        return self.filter(removed_at__isnull=True)


class ViewingManager(models.Manager.from_queryset(ShelfQuerySet)):
    """The viewings that still count, and the default way of reading them.

    The shelves ask for ``live()`` and get everything otherwise; the viewings are
    the other way round, and deliberately so. A viewing feeds every count on the
    site — the progress bar, the roll-up from episode to season to series, the
    rating averages, the diary — and a reader that forgot to exclude a viewing the
    member took back would go on counting it in silence, which is the one failure
    nobody would notice. So forgetting is the default, and the two readers that
    genuinely want the whole record say so by name through ``all_viewings``.
    """

    def get_queryset(self):
        return super().get_queryset().filter(removed_at__isnull=True)


# How long a gesture stays a slip rather than a statement. Inside it, taking
# something back destroys the row and the note that announced it, because nothing
# that short-lived is anybody's history — and the fanout runs out of band, so the
# Delete often catches up with the Create before a peer has read either. Past it,
# what was said was said: the note stands, and only the shelf moves.
#
# It delays nothing. An entry is published the moment it is made, exactly as before;
# this window is read when something is taken *back*, and never before.
CORRECTION_WINDOW = datetime.timedelta(hours=1)


# Where each table keeps the moment its statement was made, best first. The order
# is the whole content of this list: a standing is dated by its last change, not
# by the day the row was opened, and a viewing by the day it was *logged* — never
# by the day the film was seen. A viewing entered this minute for a film watched
# in 2011 is a statement one minute old, and reading it the other way would make
# every back-dated log un-retractable from the moment it was written. A run of
# episodes spoke when it opened: each later tick rewrites a post already out.
_STATEMENT_COLUMNS = ("added_date", "updated_at", "created_at", "opened_at", "watched_date")


def stated_at(row):
    """When ``row``'s statement was made, or ``None`` if the table dates nothing."""
    for column in _STATEMENT_COLUMNS:
        said_at = getattr(row, column, None)
        if said_at is not None:
            return said_at
    return None


def within_correction_window(row) -> bool:
    """Whether ``row`` was put there recently enough to be a slip and not a statement."""
    said_at = stated_at(row)
    return said_at is not None and timezone.now() - said_at <= CORRECTION_WINDOW


def asks_before_retracting(entry) -> bool:
    """Whether taking ``entry`` back is a question for the member rather than a press.

    Only when there is something to lose: a note that was published, and a gesture
    old enough that destroying it would be destroying somebody's history rather
    than tidying up a slip. Everything else comes off in one press, because asking
    a question nobody has a stake in is just a page in the way.
    """
    return bool(
        entry is not None
        and getattr(entry, "ap_object_id", "")
        and not within_correction_window(entry)
    )


def retract(entry, *, forget=False) -> bool:
    """Take a shelf row back, and say whether it was destroyed rather than marked.

    The one place the rule lives, because every shelf obeys it and a second copy
    would be a second rule. Destroying the row is what publishes a ``Delete``
    through the receivers; marking it leaves the note where it was and keeps the
    gesture in the member's own history, which reads the rows the shelf no longer
    does.
    """
    if forget or within_correction_window(entry):
        entry.delete()
        return True
    entry.removed_at = timezone.now()
    entry.save(update_fields=["removed_at"])
    return False


def swept_up_in_a_bigger_deletion(row, origin) -> bool:
    """Whether a shelf row is going because something above it is going too.

    A member destroying one of their rows is a statement withdrawn, and the
    receivers turn it into a ``Delete``. An account being erased is not, and
    cannot be: everything a withdrawal is made of leaves in the same pass — the
    note's activity, the actor whose key would sign the withdrawal, the followers
    it would be delivered to — so the receivers reach for rows that have already
    gone and the erasure fails on its way out. It did, every time, which left no
    way at all to honour somebody asking to be forgotten.

    ``origin`` is what ``delete()`` was called on. A queryset over the row's own
    table is still a deletion of these rows and stays a withdrawal; anything else
    that reaches here has swept the row up on its way past.
    """
    if origin is None or origin is row:
        return False
    return getattr(origin, "model", None) is not type(row)
