"""Turn a MyAnimeList export into entries, one per title.

The MyAnimeList number is carried so the matcher uses the correspondence table, not titles.
"""

from __future__ import annotations

from connectors.myanimelist_export import read_export
from moviebuff.catalogues import MOVIE, TV

from . import Entry, parse_date

# Scores are whole numbers out of ten, so halving is exact; zero means no score given.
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
        # The list gives no year, and the number below is a better way in.
        year=None,
        ids={"mal": str(row.mal_id)},
        link=f"https://myanimelist.net/anime/{row.mal_id}" if row.mal_id > 0 else "",
        shelf=row.shelf,
        rating=_rating(row.score),
        # A comment on a list entry is what this project calls a review.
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
