"""Where a member's grades of the year part from everyone else's.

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
from moviebuff.viewing_dates import NEWEST_FIRST
from movies.models import Watched

# How many grades of other people a film needs before their average is read as
# it stands. Below it, TMDB's figure fills the missing places.
OTHERS_ENOUGH = 5
# A gap smaller than half a star is a matter of rounding, not of taste.
GAP_WORTH_NAMING = 0.5


def _latest_per(model, grader: str, **filters):
    """A subquery picking each grader's latest grade of each film."""
    return Subquery(
        model.objects.filter(
            rating__isnull=False,
            movie=OuterRef("movie"),
            **{grader: OuterRef(grader)},
            **filters,
        )
        .order_by(*NEWEST_FIRST if model is Watched else (F("published").desc(nulls_last=True),))
        .values("pk")[:1]
    )


def others_grades(user, movies) -> dict[int, float]:
    """What everyone else gave each film: members here, other servers, then TMDB.

    One grade per account, its latest, and only grades anyone may read — the
    figure a film's own page shows, without the member whose year it is.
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
        None,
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
        None,
        "remote_actor__id",
        widely=True,
    )
    for rows in (local, remote):
        for row in rows.values("movie_id").annotate(total=Sum("rating"), n=Count("pk")):
            sums[row["movie_id"]][0] += row["total"]
            sums[row["movie_id"]][1] += row["n"]
    grades = {}
    for movie in movies:
        total, n = sums[movie.pk]
        tmdb = movie.tmdb_vote_average
        if n < OTHERS_ENOUGH and tmdb:
            total, n = total + tmdb / 2 * (OTHERS_ENOUGH - n), OTHERS_ENOUGH
        if n:
            grades[movie.pk] = total / n
    return grades


def against_others(user, read) -> dict:
    """Where the member's grades part from everyone else's, widest gap first."""
    graded = [
        (movie, viewing.rating) for movie, viewing in read.films if viewing.rating is not None
    ]
    others = others_grades(user, [movie for movie, _ in graded])
    rows = [
        {"movie": movie, "mine": mine, "others": others[movie.pk], "gap": mine - others[movie.pk]}
        for movie, mine in graded
        if movie.pk in others
    ]
    rows.sort(key=lambda row: (-abs(row["gap"]), row["movie"].display_title.casefold()))
    compared = [row for row in rows if abs(row["gap"]) >= GAP_WORTH_NAMING]
    return {
        "rows": rows,
        "kinder": [row for row in compared if row["gap"] > 0][:3],
        "harsher": [row for row in compared if row["gap"] < 0][:3],
        "mine": _mean(mine for _, mine in graded),
        "others": _mean(row["others"] for row in rows),
    }


def _mean(values) -> float | None:
    values = list(values)
    return sum(values) / len(values) if values else None
