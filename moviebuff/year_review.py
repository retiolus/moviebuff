"""A member's year in films and series: each title once in every year it was seen.

Cut in the member's time zone, where a month or a year is stored at midnight: elsewhere it shifts.
"""

from __future__ import annotations

import datetime
from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property

from django.db.models import Count, Max, Q
from django.db.models.functions import ExtractYear
from django.urls import reverse

from moviebuff.shelves import MOVIE, SERIES, decade_of
from moviebuff.viewing_dates import OLDEST_FIRST, Precision, day_in, watched_day
from moviebuff.visibility import narrowed
from movies.models import Watched, Watchlist
from people.models import Credit, Person
from tv.models import TvProgress, TvShow, TvWatch
from tv.selectors import member_ratings

# The fewest dated viewings that make a year worth drawing, and a recap worth making.
FEWEST_VIEWINGS = 5
# A year's recap is made from its 1 December, and made again until the next 31 January.
RECAP_OPENS = (12, 1)
RECAP_CLOSES = (1, 31)

# Sixteen waking hours: more of one series on one day is an import, not an evening.
EVENING_MINUTES = 16 * 60
# One episode on a day is no evening to tell of.
FEWEST_EVENING_EPISODES = 2


@dataclass
class Viewing:
    """The one viewing a title is counted by in a year: its first, as precisely as it is known."""

    when: datetime.datetime
    precision: str
    rating: float | None = None
    # The zone it was dated in, whose day it is.
    zone: str = ""
    # Written by marking a whole season or series watched: its day says when, not how many.
    swept: bool = False

    @cached_property
    def day(self) -> datetime.date | None:
        return day_in(self.when, self.zone) if self.precision == Precision.DAY else None

    @cached_property
    def month(self) -> int | None:
        if self.precision in (Precision.DAY, Precision.MONTH):
            return day_in(self.when, self.zone).month
        return None


@dataclass
class Year:
    """Everything a member's year is drawn from, read once."""

    year: int
    films: list = field(default_factory=list)
    episodes: list = field(default_factory=list)
    reviews: int = 0


def recap_opens_on(year: int) -> datetime.date:
    return datetime.date(year, *RECAP_OPENS)


def recap_closes_on(year: int) -> datetime.date:
    return datetime.date(year + 1, *RECAP_CLOSES)


def recap_year(today: datetime.date) -> int | None:
    """The year whose recap can be made or made again on ``today``, ``None`` outside its window."""
    for year in (today.year, today.year - 1):
        if recap_opens_on(year) <= today <= recap_closes_on(year):
            return year
    return None


def in_year(rows, year: int):
    """The viewings among ``rows`` dated in ``year``, each by its own day."""
    return rows.alias(seen_on=watched_day()).filter(seen_on__year=year)


def years_logged(user, visible: tuple[str, ...] | None = None) -> list[int]:
    """The years ``user`` dated a viewing in, newest first."""
    years = set()
    for rows in (
        narrowed(Watched.objects.filter(user=user), visible),
        narrowed(TvWatch.objects.filter(user=user, episode__isnull=False), visible),
    ):
        dated = rows.filter(watched_date__isnull=False).order_by()
        years.update(dated.values_list(ExtractYear(watched_day()), flat=True).distinct())
    return sorted(years, reverse=True)


# A viewing dated to the day says more than one dated to its month or year.
SHARPNESS = {Precision.YEAR: 0, Precision.MONTH: 1, Precision.DAY: 2}


def _firsts(rows, key, dated):
    """Keep each title's first viewing of the year, from rows read oldest first.

    ``dated`` gives a row's precision, moment and zone; see :func:`_sharpens`.
    """
    kept = {}
    for row in rows:
        known = kept.get(key(row))
        if known is None or _sharpens(dated(known), dated(row)):
            kept[key(row)] = row
    return list(kept.values())


def _sharpens(vague, later) -> bool:
    """Whether ``later`` gives a sharper date inside the month or year ``vague`` stands for.

    "In 2026" gives way to "on 14 July"; "in February" does not to "on 20 December".
    """
    (was, when, zone), (now, later_when, later_zone) = vague, later
    if SHARPNESS[now] <= SHARPNESS[was]:
        return False
    # Rows are read within one year, which holds them all.
    return was == Precision.YEAR or (
        day_in(when, zone).month == day_in(later_when, later_zone).month
    )


def films_seen(user, year: int, visible: tuple[str, ...] | None = None) -> list:
    """The films ``user`` saw in ``year``, each by its first viewing that year, and its grade."""
    rows = list(
        in_year(narrowed(Watched.objects.filter(user=user), visible), year)
        .select_related("movie")
        .order_by(*OLDEST_FIRST)
    )
    graded = dict(
        narrowed(
            Watched.objects.filter(
                user=user, movie_id__in={row.movie_id for row in rows}, rating__isnull=False
            ),
            visible,
        ).values_list("movie_id", "rating")
    )
    return [
        (
            row.movie,
            Viewing(
                row.watched_date, row.watched_precision, graded.get(row.movie_id), row.watched_zone
            ),
        )
        for row in _firsts(
            rows,
            lambda row: row.movie_id,
            lambda row: (row.watched_precision, row.watched_date, row.watched_zone),
        )
    ]


def episodes_seen(user, year: int, visible: tuple[str, ...] | None = None) -> list:
    """The episodes ``user`` saw in ``year``, each once, with their series.

    Episode rows only: a season marked watched writes a row of its own beside its episodes'.
    """
    # Thousands of rows on a busy year: read as values, each series once.
    rows = _firsts(
        in_year(narrowed(TvWatch.objects.filter(user=user, episode__isnull=False), visible), year)
        .order_by(*OLDEST_FIRST)
        .values(
            "episode_id",
            "episode__season__show_id",
            "watched_date",
            "watched_precision",
            "watched_zone",
            "swept_by_id",
        ),
        lambda row: row["episode_id"],
        lambda row: (row["watched_precision"], row["watched_date"], row["watched_zone"]),
    )
    shows = TvShow.objects.in_bulk({row["episode__season__show_id"] for row in rows})
    return [
        (
            shows[row["episode__season__show_id"]],
            Viewing(
                row["watched_date"],
                row["watched_precision"],
                zone=row["watched_zone"],
                swept=row["swept_by_id"] is not None,
            ),
        )
        for row in rows
    ]


def titles_seen_in(user, year: int) -> int:
    """How many films and episodes ``user`` saw in ``year``, in two counting queries."""
    films = in_year(Watched.objects.filter(user=user), year).values("movie_id").distinct().count()
    episodes = (
        in_year(TvWatch.objects.filter(user=user, episode__isnull=False), year)
        .values("episode_id")
        .distinct()
        .count()
    )
    return films + episodes


def read_year(user, year: int, visible: tuple[str, ...] | None = None) -> Year:
    """Read everything a year is drawn from, in a handful of queries."""
    reviews = sum(
        in_year(narrowed(rows, visible), year).count()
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
    """Each day dated to the day, with its titles once each, a series with how many episodes."""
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
    """The genres of the year's films and series, TMDB's words, the rest folded under "".

    A series counts once, however many of its episodes were seen.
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


def decades(read: Year) -> list[tuple[int, int]]:
    """The decades the year's films came out in, with how many films each."""
    counted = Counter(
        decade_of(movie.release_date) for movie, _ in read.films if movie.release_date
    )
    return sorted(counted.items())


def graded(user, read: Year, visible: tuple[str, ...] | None = None) -> list[dict]:
    """The year's films and series the member graded, each with the grade its page shows."""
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


def seen_times(
    user, year: int, rows: list[dict], visible: tuple[str, ...] | None = None
) -> dict[tuple[str, int], tuple[int, datetime.datetime]]:
    """How many times each title of ``rows`` was seen in ``year``, and when last.

    A series counts as many times as its most seen episode.
    """
    films = [row["title"].pk for row in rows if row["kind"] == MOVIE]
    shows = [row["title"].pk for row in rows if row["kind"] == SERIES]
    times = {}
    viewings = in_year(
        narrowed(Watched.objects.filter(user=user, movie_id__in=films), visible), year
    )
    for row in viewings.values("movie_id").annotate(n=Count("pk"), last=Max("watched_date")):
        times[(MOVIE, row["movie_id"])] = (row["n"], row["last"])
    episodes = in_year(
        narrowed(TvWatch.objects.filter(user=user, episode__season__show_id__in=shows), visible),
        year,
    )
    for row in episodes.values("episode__season__show_id", "episode_id").annotate(
        n=Count("pk"), last=Max("watched_date")
    ):
        key = (SERIES, row["episode__season__show_id"])
        n, last = times.get(key, (0, row["last"]))
        times[key] = (max(n, row["n"]), max(last, row["last"]))
    return times


def best_rated(
    rows: list[dict],
    *,
    times: dict[tuple[str, int], tuple[int, datetime.datetime]],
    others: dict[tuple[str, int], float],
    keep: int = 5,
) -> list[dict]:
    """The highest graded films and series.

    A tie goes to the most seen, then the best graded by others, then the latest seen.
    """

    def order(row: dict) -> tuple:
        key = (row["kind"], row["title"].pk)
        seen, last = times.get(key, (1, None))
        return (
            -row["mine"],
            -seen,
            -others.get(key, -1),
            -last.timestamp() if last else 0,
            row["title"].display_title.casefold(),
        )

    return sorted(rows, key=order)[:keep]


def most_seen_people(read: Year) -> tuple[list, list]:
    """Who made and who led (the first ten billed) the year's titles, most seen first.

    A series counts once, by its creators, however many of its episodes were seen.
    """
    movie_ids = [movie.pk for movie, _ in read.films]
    show_ids = {show.pk for show, _ in read.episodes}
    credits = Credit.objects.filter(Q(movie_id__in=movie_ids) | Q(show_id__in=show_ids))
    made = Counter(
        credits.filter(
            Q(movie__isnull=False, job="Director") | Q(show__isnull=False, role=Credit.Role.CREATOR)
        ).values_list("person_id", flat=True)
    )
    led = Counter(
        credits.filter(role=Credit.Role.CAST, order__lt=10).values_list("person_id", flat=True)
    )
    people = Person.objects.in_bulk(made.keys() | led.keys())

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
    """Each series of the year with its months, most watched first, and the longest evening."""
    by_show: dict[int, SeriesYear] = {}
    evenings = Counter()
    for show, viewing in read.episodes:
        row = by_show.setdefault(show.pk, SeriesYear(show))
        row.episodes += 1
        if viewing.month:
            row.months.add(viewing.month)
        if viewing.day and not viewing.swept:
            evenings[(show.pk, viewing.day)] += 1
    for pk in finished & by_show.keys():
        by_show[pk].finished = True
    rows = sorted(by_show.values(), key=lambda row: (-row.episodes, row.show.display_title))
    longest = None
    for (pk, day), count in evenings.most_common():
        if count < FEWEST_EVENING_EPISODES:
            break
        if _could_be_one_evening(by_show[pk].show, count):
            longest = (by_show[pk].show, day, count)
            break
    return rows, longest


def _could_be_one_evening(show, episodes: int) -> bool:
    """Whether so many episodes of a show could have been watched in one day.

    A whole series dated to the day it was imported is no evening.
    """
    if show.episode_runtime:
        return show.episode_runtime * episodes <= EVENING_MINUTES
    return episodes <= EVENING_MINUTES // 30


def wall(read: Year) -> list:
    """The year's films in the order seen; one dated to the month or year goes on its first day."""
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
