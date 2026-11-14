"""What writing an item needs, whichever kind of title it names."""

from __future__ import annotations

from moviebuff.viewing_dates import Precision, start_of


def viewing_date(day) -> dict:
    """Turn the day a source gave into the date a viewing is stored with.

    A source that gave no day — which is most of a MyAnimeList list, where 194 of
    206 entries carry none — leaves the viewing undated: the member did watch it,
    and nobody knows when.
    """
    if day is None:
        return {"watched_date": None, "watched_precision": Precision.UNKNOWN}
    return {"watched_date": start_of(day, Precision.DAY), "watched_precision": Precision.DAY}
