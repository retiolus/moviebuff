"""A member's year's facts, gathered once and kept as they were for a recap shared by link.

Titles and posters are read again from the catalogue, so a recap follows a corrected title.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field

from moviebuff.sensitive import Category, without_kinds
from moviebuff.shelves import MOVIE, SERIES
from moviebuff.year_against import others_for
from moviebuff.year_review import (
    Viewing,
    Year,
    caught_up,
    finished_shows,
    graded,
    graded_row,
    read_year,
    seen,
    seen_times,
    totals,
)
from movies.models import Movie
from tv.models import TvShow

SNAPSHOT_VERSION = 1


@dataclass
class Facts:
    read: Year
    grades: list = field(default_factory=list)
    others: dict = field(default_factory=dict)
    times: dict = field(default_factory=dict)
    finished: set = field(default_factory=set)
    caught: list = field(default_factory=list)
    waiting_since: datetime.datetime | None = None
    before: dict | None = None


def gather(user, year: int, visible: tuple[str, ...] | None = None, *, before=True) -> Facts:
    """Read everything a year is drawn from, as ``visible`` lets it be read."""
    read = read_year(user, year, visible)
    caught, since = caught_up(user, read, visible)
    previous = totals(read_year(user, year - 1, visible)) if before else None
    grades = graded(user, read, visible)
    return Facts(
        read=read,
        grades=grades,
        others=others_for(user, seen(read)),
        times=seen_times(user, year, grades, visible),
        finished=finished_shows(user, {show.pk for show, _ in read.episodes}, visible),
        caught=caught,
        waiting_since=since,
        before=previous if previous and (previous["films"] or previous["episodes"]) else None,
    )


def snapshot(facts: Facts) -> dict:
    """The facts as JSON, titles named by their key here."""
    read = facts.read
    return {
        "version": SNAPSHOT_VERSION,
        "year": read.year,
        "reviews": read.reviews,
        "films": [_viewing(movie.pk, viewing) for movie, viewing in read.films],
        "episodes": [_viewing(show.pk, viewing) for show, viewing in read.episodes],
        "grades": [[row["kind"], row["title"].pk, row["mine"]] for row in facts.grades],
        "others": [[kind, pk, grade] for (kind, pk), grade in facts.others.items()],
        "times": [[kind, pk, n, last.isoformat()] for (kind, pk), (n, last) in facts.times.items()],
        "finished": sorted(facts.finished),
        "caught": [movie.pk for movie in facts.caught],
        "waiting_since": facts.waiting_since.isoformat() if facts.waiting_since else None,
        "before": facts.before,
    }


def _viewing(pk: int, viewing: Viewing) -> list:
    return [
        pk,
        viewing.when.isoformat(),
        viewing.precision,
        viewing.rating,
        viewing.zone,
        viewing.swept,
    ]


def revive(data: dict) -> Facts:
    """Facts read back from :func:`snapshot` for anyone with the link.

    A title gone from the catalogue since is left out, and so is a sensitive one.
    """
    movies = without_kinds(Movie.objects.all(), Category.values, ("",)).in_bulk(
        {row[0] for row in data["films"]}
        | set(data["caught"])
        | {pk for kind, pk, _ in data["grades"] if kind == MOVIE}
    )
    shows = without_kinds(TvShow.objects.all(), Category.values, ("",)).in_bulk(
        {row[0] for row in data["episodes"]}
    )
    titles = {MOVIE: movies, SERIES: shows}
    read = Year(
        year=data["year"],
        films=_titled(data["films"], movies),
        episodes=_titled(data["episodes"], shows),
        reviews=data["reviews"],
    )
    since = data["waiting_since"]
    return Facts(
        read=read,
        grades=[
            graded_row(titles[kind][pk], kind, mine)
            for kind, pk, mine in data["grades"]
            if pk in titles[kind]
        ],
        others={(kind, pk): grade for kind, pk, grade in data["others"]},
        # An older snapshot has no times: its ties go to the others' grades.
        times={
            (kind, pk): (n, datetime.datetime.fromisoformat(last))
            for kind, pk, n, last in data.get("times", [])
        },
        finished=set(data["finished"]),
        caught=[movies[pk] for pk in data["caught"] if pk in movies],
        waiting_since=datetime.datetime.fromisoformat(since) if since else None,
        before=data["before"],
    )


def _titled(rows, titles) -> list:
    return [
        (titles[pk], Viewing(datetime.datetime.fromisoformat(when), precision, rating, *kept))
        # An older snapshot lacks the zone (read in the server's) and the sweep (none).
        for pk, when, precision, rating, *kept in rows
        if pk in titles
    ]
