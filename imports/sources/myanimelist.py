"""Turn a MyAnimeList export into entries.

One entry per title, which is the shape the file already has — a member's list
names each anime once, with their standing, their score and how far they got.
The only reading it needs is arithmetic: a score out of ten becomes one out of
five, and the number MyAnimeList knows the title by is carried across so the
matcher can look it up in a correspondence table rather than guess from a title
that is romanised differently everywhere.
"""

from __future__ import annotations

from connectors.myanimelist_export import read_export
from moviebuff.catalogues import MOVIE, TV

from . import Entry, parse_date

# MyAnimeList scores out of ten in whole numbers, and this project grades out of
# five in halves — so the conversion is exact in both directions, and a zero
# means the member gave no score rather than the lowest one.
SCORE_SCALE = 2.0


def read(fileobj) -> list[Entry] | None:
    """Return one entry per title on the list, or ``None`` if this is not one."""
    entries = read_export(fileobj)
    if entries is None:
        return None
    return [_entry(entry) for entry in entries]


def _entry(row) -> Entry:
    return Entry(
        source_ref=str(row.mal_id),
        kind=MOVIE if row.is_movie else TV,
        title=row.title,
        # The list gives no year, and the number below is a better way in than a
        # year would be.
        year=None,
        ids={"mal": str(row.mal_id)},
        shelf=row.shelf,
        rating=_rating(row.score),
        # A comment on a list entry is what this project calls a review: the
        # member's own words about the title, and the only ones the file holds.
        review=row.comments,
        watched_date=parse_date(row.finish_date) or parse_date(row.start_date),
        rewatch=row.times_watched > 0,
        episodes_watched=0 if row.is_movie else row.watched_episodes,
        episodes_total=0 if row.is_movie else row.series_episodes,
    )


def _rating(score) -> float | None:
    """Return the score out of five, or ``None`` when the member gave none."""
    if not score:
        return None
    return score / SCORE_SCALE
