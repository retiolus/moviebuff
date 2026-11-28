"""Fold a log of viewings into entries, for a source that logs each one.

A film keeps every viewing; an episode keeps the day it was first seen.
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
from . import Entry, values

# Past this many viewings on one day it is a catch-up, not a watch date (1,911 seen in one day;
# the heaviest real binge was 27): they arrive undated.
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
    language: str = ""
    watchlist: bool = False
    hidden: bool = False
    places: list = field(default_factory=list)
    # The days it was marked seen on a catch-up day, graded, reviewed, listed and given up: what
    # dates an entry naming no day seen.
    logged_on: datetime.date | None = None
    # Per episode, the catch-up day it was marked seen on; counts only while no viewing dates it.
    logged: dict = field(default_factory=dict)
    rated_on: datetime.date | None = None
    reviewed_on: datetime.date | None = None
    listed_on: datetime.date | None = None
    hidden_on: datetime.date | None = None
    # A season or series marked watched as a whole, and the last day it was.
    whole: bool = False
    whole_on: datetime.date | None = None

    def grade(self, rating: float | None, on: datetime.date | None) -> None:
        """Keep the grade the source gives, and the day it was given."""
        self.rating = rating
        if rating is not None:
            self.rated_on = on

    def comment(self, text: str, written: str, *, spoiler: bool, language: str) -> None:
        """Keep the latest comment as the review; ``written`` is a moment that sorts as text."""
        if written < self.review_at:
            return
        self.review, self.review_at = text, written
        self.reviewed_on = values.day(written)
        self.spoiler = spoiler
        self.language = language

    def intend(self, on: datetime.date | None) -> None:
        self.watchlist = True
        self.listed_on = on

    def give_up(self, on: datetime.date | None) -> None:
        self.hidden = True
        self.hidden_on = on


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

    def watch_film(
        self, work: Work | None, ref: str, day: datetime.date | None, *, logged=None
    ) -> None:
        """Log one viewing of a film under the source's reference for it.

        ``logged``: the catch-up day an undated viewing was logged on.
        """
        found = self.film(work)
        if found is not None and ref:
            found.viewings.append((ref, day))
        if found is not None and day is None and logged is not None:
            found.logged_on = min(filter(None, (found.logged_on, logged)))

    def watch_episode(
        self, work: Work | None, season: int | None, number: int | None, day, *, logged=None
    ) -> None:
        """Log one viewing of an episode, keeping the day it was first seen."""
        found = self.season(work, season)
        if found is not None and number is not None:
            found.days[number] = earlier(found.days, number, day)
            if day is None and logged is not None:
                found.logged[number] = earlier(found.logged, number, logged)

    def grade_episode(
        self, work: Work | None, season: int | None, number: int | None, rating
    ) -> None:
        """Keep a grade given to one episode, which says it was seen and not when."""
        found = self.season(work, season)
        if found is None or number is None or rating is None:
            return
        found.episode_ratings[number] = rating
        found.days.setdefault(number, None)

    def forget_crowded_days(self) -> None:
        """Take the day off every viewing on a day of catching up, once every road has landed."""
        days = [day for found in self.films.values() for _ref, day in found.viewings]
        days += [day for found in self.seasons.values() for day in found.days.values()]
        wholes = [*self.seasons.values(), *self.shows.values()]
        days += [found.whole_on for found in wholes if found.whole]
        busy = crowded(days)
        if not busy:
            return
        # The catch-up day still dates the entry as the day it was logged.
        for found in self.films.values():
            gone = [day for _ref, day in found.viewings if day in busy]
            found.viewings = [(ref, None if day in busy else day) for ref, day in found.viewings]
            if gone:
                found.logged_on = min(filter(None, (found.logged_on, *gone)))
        for found in self.seasons.values():
            for number, day in found.days.items():
                if day in busy:
                    found.logged[number] = earlier(found.logged, number, day)
            found.days = {
                number: None if day in busy else day for number, day in found.days.items()
            }
        # A season or a series marked watched whole on that day is the catch-up too.
        for found in wholes:
            if found.whole_on in busy:
                found.logged_on = min(filter(None, (found.logged_on, found.whole_on)))
                found.whole_on = None

    def entries(self) -> list[Entry]:
        """Return the entries, every season before the series it belongs to.

        The series comes last: whether it is finished decides where its grade goes.
        """
        seen = {series for (series, _n), found in self.seasons.items() if found.days or found.whole}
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
        recorded_on=_recorded_on(found, shelf),
        rewatch=len(viewings) > 1,
        viewings=viewings,
        spoiler=found.spoiler,
        language=found.language,
        lists=tuple(found.places),
    )


def _season_entry(key, found) -> Entry | None:
    series, number = key
    days = found.days
    if found.whole:
        return _whole_season(series, number, found)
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
        recorded_on=_recorded_on(found, shelf, _logged_undated(found)),
        episodes_watched=len(days),
        season_number=number,
        episode_numbers=tuple(sorted(days)),
        episode_days=tuple(sorted(days.items())),
        episode_ratings=tuple(sorted(found.episode_ratings.items())),
        spoiler=found.spoiler,
        language=found.language,
    )


def _whole_season(series, number, found) -> Entry:
    """A season the source says was watched through, with the days of the episodes it knows."""
    dated = [day for day in (found.whole_on, *found.days.values()) if day is not None]
    return Entry(
        source_ref=f"season:{series}:{number}",
        kind=TV,
        title=found.work.title,
        year=found.work.year,
        ids=found.work.ids,
        shelf=SHELF_WATCHED,
        rating=found.rating,
        review=found.review,
        watched_date=max(dated) if dated else None,
        recorded_on=_recorded_on(found, SHELF_WATCHED),
        season_number=number,
        # Only the days known: an episode graded or counted without one takes the season's.
        episode_days=tuple(sorted((n, day) for n, day in found.days.items() if day is not None)),
        episode_ratings=tuple(sorted(found.episode_ratings.items())),
        spoiler=found.spoiler,
        language=found.language,
        whole=True,
    )


def _show_entry(key, found, seen) -> Entry | None:
    """Return what the history says about a series as a whole, if anything.

    Its episodes travel on the seasons: left are grade, comment, intention, giving up and lists.
    """
    graded = found.rating is not None or bool(found.review)
    if found.whole:
        shelf = SHELF_WATCHED
    elif seen:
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
        watched_date=found.whole_on,
        recorded_on=_recorded_on(found, shelf),
        rating=found.rating,
        review=found.review,
        spoiler=found.spoiler,
        language=found.language,
        lists=tuple(found.places),
    )


def _recorded_on(found, shelf, logged_on=None) -> datetime.date | None:
    """The day the source dates the entry by: given up, listed, else marked seen or graded."""
    seen_on = (logged_on or found.logged_on) or found.rated_on or found.reviewed_on
    if shelf == SHELF_DROPPED:
        return found.hidden_on or seen_on
    if shelf == SHELF_WATCHLIST:
        return found.listed_on
    return seen_on


def _logged_undated(found) -> datetime.date | None:
    """The earliest catch-up day of the season's episodes no viewing dates."""
    days = [day for number, day in found.logged.items() if found.days.get(number) is None]
    return min(days) if days else None


def _by_day(viewing):
    _ref, day = viewing
    return (day is not None, day or datetime.date.min)
