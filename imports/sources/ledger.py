"""Fold a log of viewings into entries, for a source that logs each one.

A scrobbler's history and a media server's play log keep the same kind of
record: one row per time somebody watched a film or a single episode, with the
moment it happened. What each of them calls a title and how it spells a date is
its own business, and stays in its own module; what a pile of viewings *amounts
to* is the same question for every one of them, and is answered here once. A
film keeps every viewing, each under the source's own reference for it, so a film
seen three times is three viewings here and reading the same history again lands
on the same three. An episode keeps the day it was first seen, so a series
watched over three years falls into the right three years rather than onto the
day its last episode was.

A season is counted rather than called watched: the season's own length is
TMDB's to say, and the writing decides whether the episodes seen are all of it.
"""

from __future__ import annotations

import datetime
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from moviebuff.catalogues import MOVIE, TV

from . import DROPPED as SHELF_DROPPED
from . import WATCHED as SHELF_WATCHED
from . import WATCHLIST as SHELF_WATCHLIST
from . import Entry

# Past this many viewings on one day, the day is not when they were watched but
# when somebody caught their account up — a real history holding 1,911 on a
# single day, a library marked played in one sitting. The heaviest real day
# seen in a real history is 27 episodes, so this leaves a long binge its date and
# takes it from a catch-up, whose viewings arrive undated.
CROWDED_DAY = 30


@dataclass(frozen=True)
class Work:
    """A film or a series as the source names it: its key, and what matching reads."""

    key: str
    title: str = ""
    year: int | None = None
    ids: dict = field(default_factory=dict)


@dataclass
class Title:
    """What the source says about one film, one season or one series."""

    work: Work
    kind: str
    season_number: int | None = None
    viewings: list = field(default_factory=list)
    days: dict = field(default_factory=dict)
    episode_ratings: dict = field(default_factory=dict)
    rating: float | None = None
    review: str = ""
    review_at: str = ""
    spoiler: bool = False
    watchlist: bool = False
    hidden: bool = False
    places: list = field(default_factory=list)


class Ledger:
    """Every title a history names, keyed by the source's own key for it."""

    def __init__(self):
        self.films: dict[str, Title] = {}
        self.seasons: dict[tuple[str, int], Title] = {}
        self.shows: dict[str, Title] = {}

    def film(self, work: Work | None) -> Title | None:
        if work is None or not work.key:
            return None
        return self.films.setdefault(work.key, Title(work=work, kind=MOVIE))

    def show(self, work: Work | None) -> Title | None:
        if work is None or not work.key:
            return None
        return self.shows.setdefault(work.key, Title(work=work, kind=TV))

    def season(self, work: Work | None, number: int | None) -> Title | None:
        if work is None or not work.key or number is None:
            return None
        return self.seasons.setdefault(
            (work.key, number), Title(work=work, kind=TV, season_number=number)
        )

    def watch_film(self, work: Work | None, ref: str, day: datetime.date | None) -> None:
        """Log one viewing of a film under the source's reference for it."""
        found = self.film(work)
        if found is not None and ref:
            found.viewings.append((ref, day))

    def watch_episode(self, work: Work | None, season: int | None, number: int | None, day) -> None:
        """Log one viewing of an episode, keeping the day it was first seen."""
        found = self.season(work, season)
        if found is not None and number is not None:
            found.days[number] = earlier(found.days, number, day)

    def grade_episode(
        self, work: Work | None, season: int | None, number: int | None, rating
    ) -> None:
        """Keep a grade given to one episode, which says it was seen and not when."""
        found = self.season(work, season)
        if found is None or number is None or rating is None:
            return
        found.episode_ratings[number] = rating
        found.days.setdefault(number, None)

    def entries(self) -> list[Entry]:
        """Return the entries, every season before the series it belongs to.

        A series is written after its seasons on purpose: whether it is finished,
        which decides where its grade goes and whether it may be called dropped,
        is only known once their episodes are ticked off.
        """
        seen = {series for (series, _number), found in self.seasons.items() if found.days}
        films = [_film_entry(key, found) for key, found in self.films.items()]
        seasons = [_season_entry(key, found) for key, found in self.seasons.items()]
        shows = [_show_entry(key, found, key in seen) for key, found in self.shows.items()]
        return [entry for entry in (*films, *seasons, *shows) if entry is not None]


def crowded(days: Iterable[datetime.date | None]) -> set[datetime.date]:
    """Return the days that hold more viewings than anybody watches in one."""
    counted = Counter(day for day in days if day is not None)
    return {day for day, count in counted.items() if count > CROWDED_DAY}


def earlier(days, number, day):
    """Return the day an episode was first seen, an undated viewing counting last."""
    if number not in days:
        return day
    known = [found for found in (days[number], day) if found is not None]
    return min(known) if known else None


def _film_entry(key, found) -> Entry | None:
    viewings = tuple(sorted(found.viewings, key=_by_day))
    days = [day for _ref, day in viewings if day is not None]
    if viewings or found.rating is not None or found.review:
        shelf = SHELF_WATCHED
    else:
        shelf = SHELF_WATCHLIST if found.watchlist else ""
    if not shelf and not found.places:
        return None
    return Entry(
        source_ref=f"movie:{key}",
        kind=MOVIE,
        title=found.work.title,
        year=found.work.year,
        ids=found.work.ids,
        shelf=shelf,
        rating=found.rating,
        review=found.review,
        watched_date=min(days) if days else None,
        rewatch=len(viewings) > 1,
        viewings=viewings,
        spoiler=found.spoiler,
        lists=tuple(found.places),
    )


def _season_entry(key, found) -> Entry | None:
    series, number = key
    days = found.days
    if days:
        shelf = ""
    elif found.rating is not None or found.review:
        shelf = SHELF_WATCHED
    elif found.watchlist:
        shelf = SHELF_WATCHLIST
    else:
        return None
    dated = [day for day in days.values() if day is not None]
    return Entry(
        source_ref=f"season:{series}:{number}",
        kind=TV,
        title=found.work.title,
        year=found.work.year,
        ids=found.work.ids,
        shelf=shelf,
        rating=found.rating,
        review=found.review,
        watched_date=max(dated) if dated else None,
        episodes_watched=len(days),
        season_number=number,
        episode_numbers=tuple(sorted(days)),
        episode_days=tuple(sorted(days.items())),
        episode_ratings=tuple(sorted(found.episode_ratings.items())),
        spoiler=found.spoiler,
    )


def _show_entry(key, found, seen) -> Entry | None:
    """Return what the history says about a series as a whole, if anything.

    Its episodes travel on the seasons. What is left for the series itself is a
    grade, a comment, an intention, giving it up, and the lists it is on.
    """
    graded = found.rating is not None or bool(found.review)
    if seen:
        shelf = SHELF_DROPPED if found.hidden else ""
    elif graded:
        shelf = SHELF_WATCHED
    else:
        shelf = SHELF_WATCHLIST if found.watchlist else ""
    if not shelf and not graded and not found.places:
        return None
    return Entry(
        source_ref=f"show:{key}",
        kind=TV,
        title=found.work.title,
        year=found.work.year,
        ids=found.work.ids,
        shelf=shelf,
        rating=found.rating,
        review=found.review,
        spoiler=found.spoiler,
        lists=tuple(found.places),
    )


def _by_day(viewing):
    _ref, day = viewing
    return (day is not None, day or datetime.date.min)
