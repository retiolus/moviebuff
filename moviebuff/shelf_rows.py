"""What a taken-back shelf row is, written once for every table that keeps a shelf.

A row taken back is marked and kept: its published note is out there and the history shows it.
"""

import datetime

from django.contrib import messages
from django.db import models
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.utils import timezone
from django.utils.translation import gettext as _


class ShelfQuerySet(models.QuerySet):
    def live(self):
        return self.filter(removed_at__isnull=True)


class ViewingManager(models.Manager.from_queryset(ShelfQuerySet)):
    """The viewings that still count, and the default way of reading them.

    Excluding is the default: a reader forgetting would silently count a viewing taken back.
    """

    def get_queryset(self):
        return super().get_queryset().filter(removed_at__isnull=True)


# How long a gesture stays a slip: inside it, taking back destroys the row and its note.
# Read only when taking *back*; nothing is delayed.
CORRECTION_WINDOW = datetime.timedelta(hours=1)


# Where each table keeps when an entry was made, best first: a viewing by the day *logged*, not
# seen, or a back-dated log could never be retracted.
_STATEMENT_COLUMNS = ("added_date", "updated_at", "created_at", "watched_date")


def stated_at(row, arrived=None):
    """When ``row``'s post was published, or when it was added if it has none."""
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
    said_at = stated_at(row, arrived)
    return said_at is not None and timezone.now() - said_at <= CORRECTION_WINDOW


def has_a_post(row) -> bool:
    if getattr(row, "ap_object_id", ""):
        return True
    run = getattr(row, "session", None)
    return run is not None and run.activity_id is not None


def asks_before_retracting(entry) -> bool:
    """Whether taking ``entry`` back is a question for the member rather than a press.

    Only when there is something to lose: a published note, and a gesture too old to be a slip.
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
    if "forget" in request.POST:
        return True
    if "keep" in request.POST or not asks:
        return False
    return None


def ask_first(request: HttpRequest, page: str) -> HttpResponse:
    if request.headers.get("HX-Request"):
        response = HttpResponse(status=204)
        response["HX-Redirect"] = page
        return response
    return HttpResponseRedirect(page, status=303)


def tell_retracted(request: HttpRequest, forget: bool) -> None:
    if "keep" in request.POST or "forget" in request.POST:
        messages.success(
            request,
            _("Taken off, and the post deleted.")
            if forget
            else _("Taken off. Your post stays where it was published."),
        )
