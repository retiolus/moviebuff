"""Where a member's grades of the year part from everyone else's, film or series.

"Everyone else" is every grade this server can read of a film: its members',
and those of accounts on other servers that reached it. A film few people here
graded leans on TMDB for the rest, so that the comparison is never with what
two strangers happened to think.
"""

from __future__ import annotations

from collections import defaultdict

from django.db.models import Count, F, OuterRef, Subquery, Sum

from fedi.audience import OPEN_VISIBILITIES, PUBLIC_AUDIENCE
from fedi.models import FediRemoteReview
from fedi.services.accounts import without_removed
from fedi.services.blocks import unseen_by
from moviebuff.shelves import MOVIE, SERIES
from moviebuff.viewing_dates import NEWEST_FIRST
from movies.models import Watched
from tv.selectors import others_show_grades

# How many grades of other people a film needs before their average is read as
# it stands. Below it, TMDB's figure fills the missing places.
OTHERS_ENOUGH = 5
# A gap smaller than half a star is a matter of rounding, not of taste.
GAP_WORTH_NAMING = 0.5


def _latest_per(model, grader: str, **filters):
    """A subquery picking each grader's latest standing grade of each film.

    A peer's note a moderator removed is not one of them, so the grade before
    it counts, as on the film's own page.
    """
    candidates = model.objects.filter(
        rating__isnull=False,
        movie=OuterRef("movie"),
        **{grader: OuterRef(grader)},
        **filters,
    )
    if model is FediRemoteReview:
        candidates = without_removed(candidates, "ap_id", as_minted=True)
        newest = (F("published").desc(nulls_last=True),)
    else:
        newest = NEWEST_FIRST
    return Subquery(candidates.order_by(*newest).values("pk")[:1])


def others_grades(user, movies) -> dict[int, float | None]:
    """What everyone else gave each film: members here, other servers, then TMDB.

    One grade per account, its latest, and only grades anyone may read — the
    figure a film's own page shows, without the member whose year it is and
    without the accounts they or the moderators keep away.
    Below :data:`OTHERS_ENOUGH` grades, TMDB's average stands in for the
    missing ones, so a film nobody here graded still has a place to stand.
    """
    ids = [movie.pk for movie in movies]
    sums: dict[int, list[float]] = defaultdict(lambda: [0.0, 0])
    local = unseen_by(
        Watched.objects.filter(
            movie_id__in=ids,
            rating__isnull=False,
            visibility__in=OPEN_VISIBILITIES,
            pk=_latest_per(Watched, "user", visibility__in=OPEN_VISIBILITIES),
        ).exclude(user=user),
        user,
        "user__fediactor__actor_id",
        widely=True,
    )
    remote = unseen_by(
        without_removed(
            FediRemoteReview.objects.filter(
                movie_id__in=ids,
                rating__isnull=False,
                audience=PUBLIC_AUDIENCE,
                pk=_latest_per(FediRemoteReview, "remote_actor", audience=PUBLIC_AUDIENCE),
            ),
            "ap_id",
            as_minted=True,
        ),
        user,
        "remote_actor__id",
        widely=True,
    )
    for rows in (local, remote):
        for row in rows.values("movie_id").annotate(total=Sum("rating"), n=Count("pk")):
            sums[row["movie_id"]][0] += row["total"]
            sums[row["movie_id"]][1] += row["n"]
    return {movie.pk: _with_tmdb(*sums[movie.pk], movie.tmdb_vote_average) for movie in movies}


def _with_tmdb(total: float, count: int, tmdb: float | None) -> float | None:
    """An average of ``count`` grades, TMDB standing in for the ones missing.

    TMDB grades out of ten, so its figure is halved onto the same five stars.
    """
    if count < OTHERS_ENOUGH and tmdb:
        total, count = total + tmdb / 2 * (OTHERS_ENOUGH - count), OTHERS_ENOUGH
    return total / count if count else None


def others_for(user, rows: list[dict]) -> dict[tuple[str, int], float]:
    """What everyone else gave each film or series of ``rows``, keyed ``(kind, pk)``.

    ``rows`` are :func:`moviebuff.year_review.graded`'s shape: films and series alike.
    """
    films = [row["title"] for row in rows if row["kind"] == MOVIE]
    shows = {row["title"].pk: row["title"] for row in rows if row["kind"] == SERIES}
    others = {(MOVIE, pk): grade for pk, grade in others_grades(user, films).items()}
    sums = others_show_grades(user, list(shows))
    for pk, show in shows.items():
        others[(SERIES, pk)] = _with_tmdb(*sums.get(pk, (0.0, 0)), show.tmdb_vote_average)
    return {key: grade for key, grade in others.items() if grade is not None}


def against_others(graded: list[dict], others: dict[tuple[str, int], float]) -> dict:
    """Where the member's grades part from everyone else's, widest gap first.

    ``others`` is :func:`others_for` of at least the titles graded.
    """
    rows = []
    for row in graded:
        theirs = others.get((row["kind"], row["title"].pk))
        if theirs is not None:
            rows.append({**row, "others": theirs, "gap": row["mine"] - theirs})
    rows.sort(key=lambda row: (-abs(row["gap"]), row["title"].display_title.casefold()))
    compared = [row for row in rows if abs(row["gap"]) >= GAP_WORTH_NAMING]
    return {
        "rows": rows,
        "kinder": [row for row in compared if row["gap"] > 0][:3],
        "harsher": [row for row in compared if row["gap"] < 0][:3],
        "mine": _mean(row["mine"] for row in rows),
        "others": _mean(row["others"] for row in rows),
    }


def best_by_others(
    seen: list[dict], others: dict[tuple[str, int], float], keep: int = 5
) -> list[dict]:
    """The year's titles everyone else graded highest, for a member who graded none.

    Each row carries the others' grade as its own ``mine`` is empty.
    """
    rows = [
        {**row, "others": others[(row["kind"], row["title"].pk)]}
        for row in seen
        if (row["kind"], row["title"].pk) in others
    ]
    rows.sort(key=lambda row: (-row["others"], row["title"].display_title.casefold()))
    return rows[:keep]


def _mean(values) -> float | None:
    values = list(values)
    return sum(values) / len(values) if values else None
