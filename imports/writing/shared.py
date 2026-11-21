"""What writing an item needs, whichever kind of title it names."""

from __future__ import annotations

import datetime

from django.utils import timezone

from moviebuff.viewing_dates import Precision, start_of


class Unwritten(str):
    """What a row has to tell the member when it wrote nothing to their account.

    Shown on the result like any outcome, but not counted among what was added.
    """


def joined(*lines) -> str:
    """Return the outcome lines a write produced as one, skipping the empty ones."""
    return " ".join(str(line) for line in lines if line)


def viewing_date(day) -> dict:
    """Turn the day a source gave into the date a viewing is stored with.

    A source that gave no day — which is most of a MyAnimeList list, where 194 of
    206 entries carry none — leaves the viewing undated: the member did watch it,
    and nobody knows when.
    """
    if day is None:
        return {"watched_date": None, "watched_precision": Precision.UNKNOWN}
    moment = timezone.now() if day == timezone.localdate() else start_of(day, Precision.DAY)
    return {"watched_date": moment, "watched_precision": Precision.DAY}


def day_of(value) -> datetime.date | None:
    """Read back a day an item stores as ISO text, ``None`` when it holds none."""
    try:
        return datetime.date.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None
