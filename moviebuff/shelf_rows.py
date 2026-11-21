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

from django.contrib import messages
from django.db import models
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.utils import timezone
from django.utils.translation import gettext as _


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


# Where each table keeps the moment an entry with no post of its own was made,
# best first. A standing is dated by its last change, and a viewing by the day it
# was *logged* — never by the day the film was seen: a viewing entered this minute
# for a film watched in 2011 is a statement one minute old, and reading it the other
# way would make every back-dated log un-retractable from the moment it was written.
_STATEMENT_COLUMNS = ("added_date", "updated_at", "created_at", "opened_at", "watched_date")


def stated_at(row, arrived=None):
    """When ``row``'s post was published, or when it was added if it has none.

    An episode in an evening counts from the evening's last tick, unless it has a post of its own.
    """
    if hasattr(row, "ticks"):
        if hasattr(row, "latest_tick_at"):
            latest = row.latest_tick_at
        else:
            latest = row.ticks.aggregate(latest=models.Max("created_at"))["latest"]
        candidates = [moment for moment in (latest, arrived) if moment is not None]
        return max(candidates) if candidates else row.opened_at
    note = getattr(row, "activity", None)
    run = getattr(row, "session", None)
    if note is not None and run is not None:
        return note.created_at
    if note is not None:
        logged = getattr(row, "created_at", None) if hasattr(row, "watched_date") else None
        return min(note.created_at, logged) if logged is not None else note.created_at
    if run is not None:
        return stated_at(run)
    for column in _STATEMENT_COLUMNS:
        said_at = getattr(row, column, None)
        if said_at is not None:
            return said_at
    return None


def within_correction_window(row, arrived=None) -> bool:
    """Whether ``row`` was put there recently enough to be a slip and not a statement."""
    said_at = stated_at(row, arrived)
    return said_at is not None and timezone.now() - said_at <= CORRECTION_WINDOW


def has_a_post(row) -> bool:
    """Whether ``row`` has a post: its own, or its evening's."""
    if getattr(row, "ap_object_id", ""):
        return True
    run = getattr(row, "session", None)
    return run is not None and run.activity_id is not None


def asks_before_retracting(entry) -> bool:
    """Whether taking ``entry`` back is a question for the member rather than a press.

    Only when there is something to lose: a note that was published, and a gesture
    old enough that destroying it would be destroying somebody's history rather
    than tidying up a slip. Everything else comes off in one press, because asking
    a question nobody has a stake in is just a page in the way.
    """
    return bool(entry is not None and has_a_post(entry) and not within_correction_window(entry))


def retract(entry, *, forget=False) -> bool:
    """Take a shelf row back; return whether it was destroyed rather than marked.

    Only a row whose post is over an hour old stays, marked, unless ``forget``.
    """
    if forget or not has_a_post(entry) or within_correction_window(entry):
        entry.delete()
        return True
    entry.removed_at = timezone.now()
    entry.save(update_fields=["removed_at"])
    return False


def retract_answer(request: HttpRequest, asks: bool) -> bool | None:
    """``True`` to delete the post, ``False`` to keep it, ``None`` to ask first."""
    if "forget" in request.POST:
        return True
    if "keep" in request.POST or not asks:
        return False
    return None


def ask_first(request: HttpRequest, page: str) -> HttpResponse:
    """Send the member to ``page``, which asks what becomes of the post."""
    if request.headers.get("HX-Request"):
        response = HttpResponse(status=204)
        response["HX-Redirect"] = page
        return response
    return HttpResponseRedirect(page, status=303)


def tell_retracted(request: HttpRequest, forget: bool) -> None:
    """Say what became of the post, after the asking page was answered."""
    if "keep" in request.POST or "forget" in request.POST:
        messages.success(
            request,
            _("Taken off, and the post deleted.")
            if forget
            else _("Taken off. Your post stays where it was published."),
        )
