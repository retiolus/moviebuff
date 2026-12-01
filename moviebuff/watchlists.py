"""Put a title on a watchlist and take it off, written once for films and series."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.contrib.auth.base_user import AbstractBaseUser
from django.db import IntegrityError, transaction
from django.db.models import Model, Q, QuerySet
from django.utils import timezone

from fedi.audience import up_to
from fedi.utils import may_deliver
from moviebuff.shelf_rows import retract
from moviebuff.viewing_dates import end_of
from moviebuff.viewings import SOURCE_MANUAL
from moviebuff.visibility import default_for

if TYPE_CHECKING:
    from fedi.models import FediActivity


def shelve(
    model: type[Model], user: AbstractBaseUser, *, source: str = SOURCE_MANUAL, **title: Any
) -> tuple[Model, bool]:
    """Put ``title`` on ``user``'s watchlist, unless it is there already.

    Returns the live row and whether this call wrote it; a racing press finds the first's row.
    """
    entries = model.objects.live().filter(user=user, **title)
    entry = entries.first()
    if entry is not None:
        return entry, False
    try:
        entry = model.objects.create(
            user=user, visibility=default_for(user), source=source, **title
        )
    except IntegrityError:
        if transaction.get_connection().in_atomic_block:
            raise
        return entries.get(), False
    return entry, True


def unshelve(
    model: type[Model], user: AbstractBaseUser, *, forget: bool = False, **title: Any
) -> list[tuple[Model, bool]]:
    """Take ``title`` off ``user``'s watchlist, by the rule of :mod:`moviebuff.shelf_rows`.

    ``forget`` destroys the row even past the correction window; returns each row and if it went.
    """
    return [
        (entry, retract(entry, forget=forget))
        for entry in model.objects.live().filter(user=user, **title)
    ]


def take_off_after(
    entries: QuerySet,
    viewing: Model,
    *,
    note: FediActivity | None,
    filed: Q | None = None,
) -> list[Model]:
    """Mark removed the live ``entries`` added by the end of the period ``viewing`` is dated to.

    Returns those a ``Remove`` must announce.
    """
    profile = getattr(viewing.user, "userprofile", None)
    latest = end_of(viewing.watched_date, viewing.watched_precision, viewing.watched_zone)
    if latest is None or not getattr(profile, "watching_clears_watchlist", True):
        return []
    answered = entries.live().filter(added_date__lte=latest)
    told = list(answered.exclude(pk__in=_moved_by(viewing.user, note, answered, filed)))
    now = timezone.now()
    answered.update(removed_at=now)
    for entry in told:
        entry.removed_at = now
    return told


def _moved_by(user, note, entries, filed):
    """The ``entries`` a sent ``note`` already took off a peer's watchlist (NeoDB has one shelf)."""
    if note is None or note.backfilled or note.deleted_at is not None or not may_deliver(user):
        return entries.none().values("pk")
    return entries.filter(filed or Q(), visibility__in=up_to(note.visibility)).values("pk")
