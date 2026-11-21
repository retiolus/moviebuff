"""A member's year in films and series, read off what they logged.

A film counts once in each year it was seen: a film seen in 2020 and again in
2026 is in both, and seen twice in 2026 it is in 2026 once. An episode counts
the same way, and a series is in a year when one of its episodes is. Nothing is
counted twice within a year and nothing is guessed: a viewing nobody dated is in
no year, one dated to the month has no day, and one dated to the year has no
month either.

The year is cut in the server's time zone, the one a month or a year is stored
at the first midnight of (:mod:`moviebuff.viewing_dates`); cutting it anywhere
else would push "January 2026" back into 2025.
"""

from __future__ import annotations

import datetime
from collections import Counter
from dataclasses import dataclass, field

from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from moviebuff.shelves import MOVIE, SERIES, decade_of
from moviebuff.viewing_dates import OLDEST_FIRST, Precision
from moviebuff.visibility import narrowed
from movies.models import Watched, Watchlist
from people.models import Credit
from tv.models import TvProgress, TvWatch
from tv.selectors import member_ratings

# How many dated viewings make a year worth drawing: below it the current year
# asks for more, and no recap is made of it.
FEWEST_VIEWINGS = 5

# Sixteen waking hours: more of one series on one day is an import, not an evening.
EVENING_MINUTES = 16 * 60


@dataclass
class Viewing:
    """The one viewing a title is counted by in a year: its first."""

    when: datetime.datetime
    precision: str
    rating: float | None = None

    @property
    def day(self) -> datetime.date | None:
        return timezone.localdate(self.when) if self.precision == Precision.DAY else None

    @property
    def month(self) -> int | None:
        if self.precision in (Precision.DAY, Precision.MONTH):
            return timezone.localtime(self.when).month
        return None


@dataclass
class Year:
    """Everything a member's year is drawn from, read once."""

    year: int
    films: list = field(default_factory=list)
    episodes: list = field(default_factory=list)
    reviews: int = 0


def bounds(year: int) -> tuple[datetime.datetime, datetime.datetime]:
    """The first moment of ``year`` and of the year after, in the server's zone."""
    zone = timezone.get_current_timezone()
    return (
        datetime.datetime(year, 1, 1, tzinfo=zone),
        datetime.datetime(year + 1, 1, 1, tzinfo=zone),
    )


def years_logged(user, visible: tuple[str, ...] | None = None) -> list[int]:
    """The years ``user`` dated a viewing in, newest first."""
    years = set()
    for rows in (
        narrowed(Watched.objects.filter(user=user), visible),
        narrowed(TvWatch.objects.filter(user=user, episode__isnull=False), visible),
    ):
        years.update(day.year for day in rows.dates("watched_date", "year"))
    return sorted(years, reverse=True)


def _firsts(rows, key):
    """Keep each title's first viewing of the year, from rows read oldest first."""
    kept = {}
    for row in rows:
        kept.setdefault(key(row), row)
    return list(kept.values())


def films_seen(user, year: int, visible: tuple[str, ...] | None = None) -> list:
    """The films ``user`` saw in ``year``, each by its first viewing that year.

    The grade kept is the latest one given that year: a rewatch later in the
    same year is where a member most often changes their mind.
    """
    start, end = bounds(year)
    rows = list(
        narrowed(Watched.objects.filter(user=user), visible)
        .filter(watched_date__gte=start, watched_date__lt=end)
        .select_related("movie")
        .order_by(*OLDEST_FIRST)
    )
    graded = {}
    for row in rows:
        if row.rating is not None:
            graded[row.movie_id] = row.rating
    return [
        (row.movie, Viewing(row.watched_date, row.watched_precision, graded.get(row.movie_id)))
        for row in _firsts(rows, lambda row: row.movie_id)
    ]


def episodes_seen(user, year: int, visible: tuple[str, ...] | None = None) -> list:
    """The episodes ``user`` saw in ``year``, each once, with their series.

    Only episode rows: marking a season writes one for the season and one for
    each of its episodes, and counting both would count the season twice.
    """
    start, end = bounds(year)
    rows = (
        narrowed(TvWatch.objects.filter(user=user, episode__isnull=False), visible)
        .filter(watched_date__gte=start, watched_date__lt=end)
        .select_related("episode__season__show")
        .order_by(*OLDEST_FIRST)
    )
    return [
        (row.episode.season.show, Viewing(row.watched_date, row.watched_precision))
        for row in _firsts(rows, lambda row: row.episode_id)
    ]


def titles_seen_in(user, year: int) -> int:
    """How many films and episodes ``user`` saw in ``year``, in two counting queries."""
    start, end = bounds(year)
    dated = {"watched_date__gte": start, "watched_date__lt": end}
    films = Watched.objects.filter(user=user, **dated).values("movie_id").distinct().count()
    episodes = (
        TvWatch.objects.filter(user=user, episode__isnull=False, **dated)
        .values("episode_id")
        .distinct()
        .count()
    )
    return films + episodes


def read_year(user, year: int, visible: tuple[str, ...] | None = None) -> Year:
    """Read everything a year is drawn from, in a handful of queries."""
    start, end = bounds(year)
    reviews = sum(
        narrowed(rows, visible).filter(watched_date__gte=start, watched_date__lt=end).count()
        for rows in (
            Watched.objects.filter(user=user).exclude(review=""),
            TvWatch.objects.filter(user=user).exclude(review=""),
        )
    )
    return Year(
        year=year,
        films=films_seen(user, year, visible),
        episodes=episodes_seen(user, year, visible),
        reviews=reviews,
    )


def undated(user, visible: tuple[str, ...] | None = None) -> int:
    """How many viewings carry no date, and so belong to no year at all."""
    return sum(
        narrowed(rows, visible).filter(watched_precision=Precision.UNKNOWN).count()
        for rows in (
            Watched.objects.filter(user=user),
            TvWatch.objects.filter(user=user, episode__isnull=False),
        )
    )


def totals(read: Year) -> dict:
    """The four figures a year opens on."""
    film_minutes = sum(movie.runtime_minutes or 0 for movie, _ in read.films)
    episode_minutes = sum(show.episode_runtime or 0 for show, _ in read.episodes)
    hours = round((film_minutes + episode_minutes) / 60)
    return {
        "films": len(read.films),
        "episodes": len(read.episodes),
        "series": len({show.pk for show, _ in read.episodes}),
        "hours": hours,
        "days": hours // 24,
        "reviews": read.reviews,
    }


def days_watched(read: Year) -> Counter:
    """How many titles were seen on each day dated to the day."""
    return Counter(
        viewing.day for _title, viewing in (*read.films, *read.episodes) if viewing.day is not None
    )


def titles_by_day(read: Year) -> dict[datetime.date, list[tuple[str, int]]]:
    """What was seen on each day dated to the day: each title once, with how many.

    A film is seen once a day; a series counts the episodes of it seen that day.
    """
    days: dict[datetime.date, Counter] = {}
    for title, viewing in (*read.films, *read.episodes):
        if viewing.day is not None:
            days.setdefault(viewing.day, Counter())[title.display_title] += 1
    return {day: sorted(counted.items()) for day, counted in days.items()}


def longest_run(days) -> tuple[int, datetime.date | None]:
    """The most days in a row with something seen, and the first of them."""
    best, best_start, run, run_start, previous = 0, None, 0, None, None
    for day in sorted(days):
        if previous is not None and day - previous == datetime.timedelta(days=1):
            run += 1
        else:
            run, run_start = 1, day
        if run > best:
            best, best_start = run, run_start
        previous = day
    return best, best_start


def favourite_weekday(days) -> int | None:
    """The day of the week most often watched on, Monday as 0."""
    counted = Counter(day.weekday() for day in days)
    return counted.most_common(1)[0][0] if counted else None


def genres(read: Year, keep: int = 5) -> list[tuple[str, int]]:
    """The genres of the year's films and series, the rest folded into one under "".

    Genres are TMDB's own words, the ones a shelf is narrowed by.

    A series counts once, however many of its episodes were seen: a long show
    would otherwise make its genre the year's on its own.
    """
    shows = {show.pk: show for show, _ in read.episodes}.values()
    counted = Counter(
        genre
        for title in (*(movie for movie, _ in read.films), *shows)
        for genre in (title.genres or [])
    )
    top = counted.most_common(keep)
    rest = sum(counted.values()) - sum(count for _, count in top)
    return [*top, ("", rest)] if rest else top


def decades(read: Year) -> tuple[list[tuple[int, int]], object, object]:
    """The decades the year's films came out in, with the oldest and newest film."""
    dated = [movie for movie, _ in read.films if movie.release_date]
    counted = Counter(decade_of(movie.release_date) for movie in dated)
    if not dated:
        return [], None, None
    by_release = sorted(dated, key=lambda movie: movie.release_date)
    return sorted(counted.items()), by_release[0], by_release[-1]


def graded(user, read: Year, visible: tuple[str, ...] | None = None) -> list[dict]:
    """The year's films and series the member graded, each with its grade.

    A film's grade is the last one given that year; a series' is the grade its
    page shows for the member, folded up from seasons and episodes.
    """
    rows = [
        graded_row(movie, MOVIE, viewing.rating)
        for movie, viewing in read.films
        if viewing.rating is not None
    ]
    shows = {show.pk: show for show, _ in read.episodes}
    for pk, grade in member_ratings(user, list(shows), visible).items():
        rows.append(graded_row(shows[pk], SERIES, grade))
    return rows


def seen(read: Year) -> list[dict]:
    """The year's films and series once each, in :func:`graded`'s shape, ungraded."""
    shows = {show.pk: show for show, _ in read.episodes}
    return [graded_row(movie, MOVIE, None) for movie, _ in read.films] + [
        graded_row(show, SERIES, None) for show in shows.values()
    ]


def graded_row(title, kind: str, grade: float | None) -> dict:
    href = reverse("movie_details", args=[title.pk]) if kind == MOVIE else title.get_absolute_url()
    return {"title": title, "kind": kind, "href": href, "mine": grade}


def best_rated(rows: list[dict], keep: int = 5) -> list[dict]:
    """The highest graded films and series, a tie read by title."""
    return sorted(rows, key=lambda row: (-row["mine"], row["title"].display_title.casefold()))[
        :keep
    ]


def most_seen_people(read: Year) -> tuple[list, list]:
    """Who made and who led the year's films and series, most seen first.

    The first list is a film's directors and a series' creators, the people a
    reader thinks of as having made it. Leading means among the first ten
    billed: further down a name is a face in a crowd. A series counts once,
    however many of its episodes were seen.
    """
    movie_ids = [movie.pk for movie, _ in read.films]
    show_ids = {show.pk for show, _ in read.episodes}
    credits = Credit.objects.filter(
        Q(movie_id__in=movie_ids) | Q(show_id__in=show_ids)
    ).select_related("person")
    made, led = Counter(), Counter()
    people = {}
    for credit in credits.filter(
        Q(movie__isnull=False, job="Director") | Q(show__isnull=False, role=Credit.Role.CREATOR)
    ):
        made[credit.person_id] += 1
        people[credit.person_id] = credit.person
    for credit in credits.filter(role=Credit.Role.CAST, order__lt=10):
        led[credit.person_id] += 1
        people[credit.person_id] = credit.person

    def ranked(counted):
        return sorted(
            ((people[pk], count) for pk, count in counted.items()),
            key=lambda pair: (-pair[1], pair[0].name.casefold()),
        )

    return ranked(made), ranked(led)


@dataclass
class SeriesYear:
    show: object
    episodes: int = 0
    months: set = field(default_factory=set)
    finished: bool = False


def finished_shows(user, show_ids, visible: tuple[str, ...] | None = None) -> set[int]:
    """Which of these series the member has seen to the end."""
    return set(
        narrowed(
            TvProgress.objects.filter(
                user=user, show_id__in=show_ids, state=TvProgress.WATCHED, removed_at__isnull=True
            ),
            visible,
        ).values_list("show_id", flat=True)
    )


def series(read: Year, finished: set[int]) -> tuple[list[SeriesYear], tuple | None]:
    """Each series of the year with the months it was watched in, most watched first.

    Also the longest evening: the most episodes of one series seen on one day.
    """
    by_show: dict[int, SeriesYear] = {}
    evenings = Counter()
    for show, viewing in read.episodes:
        row = by_show.setdefault(show.pk, SeriesYear(show))
        row.episodes += 1
        if viewing.month:
            row.months.add(viewing.month)
        if viewing.day:
            evenings[(show.pk, viewing.day)] += 1
    for pk in finished & by_show.keys():
        by_show[pk].finished = True
    rows = sorted(by_show.values(), key=lambda row: (-row.episodes, row.show.display_title))
    longest = None
    for (pk, day), count in evenings.most_common():
        if _could_be_one_evening(by_show[pk].show, count):
            longest = (by_show[pk].show, day, count)
            break
    return rows, longest


def _could_be_one_evening(show, episodes: int) -> bool:
    """Whether so many episodes of a show could have been watched in one day.

    A whole series dated to the day it was imported is a record of the past,
    not a binge, and naming it the longest evening would be naming a mistake.
    """
    if show.episode_runtime:
        return show.episode_runtime * episodes <= EVENING_MINUTES
    return episodes <= EVENING_MINUTES // 30


def wall(read: Year) -> list:
    """The year's films in the order they were seen.

    Ordered by the date as stored, which puts a film dated only to March on the
    first of March, and one dated only to the year on the first of January: as
    close as the member let it be.
    """
    return sorted(read.films, key=lambda pair: pair[1].when)


def caught_up(
    user, read: Year, visible: tuple[str, ...] | None = None
) -> tuple[list, datetime.datetime | None]:
    """The year's films that had been waiting on the watchlist, and the longest wait."""
    first_seen = {movie.pk: viewing.when for movie, viewing in read.films}
    waited = {}
    rows = narrowed(Watchlist.objects.filter(user=user, movie_id__in=first_seen), visible)
    for row in rows.select_related("movie"):
        seen_on = first_seen[row.movie_id]
        # Taken back off before it was seen, it had stopped waiting.
        still_waiting = row.removed_at is None or row.removed_at >= seen_on
        if row.added_date < seen_on and still_waiting:
            known = waited.get(row.movie_id)
            if known is None or row.added_date < known[1]:
                waited[row.movie_id] = (row.movie, row.added_date)
    rows = sorted(waited.values(), key=lambda pair: pair[1])
    return [movie for movie, _ in rows], (rows[0][1] if rows else None)
