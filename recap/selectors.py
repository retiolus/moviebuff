"""Who is told, and when, that their recap of a year is ready."""

from __future__ import annotations

import datetime

from django.db.models import F

from moviebuff.year_review import FEWEST_VIEWINGS, RECAP_MONTH, in_year, titles_seen_in
from movies.models import Watched

from .models import POST, BannerDismissal, Recap


def banner_year(user, today: datetime.date) -> int | None:
    """The year whose recap ``user`` is told about on every page, or ``None``.

    Only in January, with enough viewings, until they close the banner or make the recap.
    """
    if not user.is_authenticated or today.month != RECAP_MONTH:
        return None
    return _waiting(user, today.year - 1)


def _waiting(user, year: int) -> int | None:
    """``year`` while its recap waits to be made and nobody said not to tell of it again."""
    if BannerDismissal.objects.filter(user=user, year=year).exists():
        return None
    if Recap.objects.filter(user=user, year=year).exists():
        return None
    return year if titles_seen_in(user, year) >= FEWEST_VIEWINGS else None


# How many posters stand on the banner.
BANNER_POSTERS = 3


def banner(user, today: datetime.date) -> dict | None:
    """What the January banner draws: the year, and a few posters from it."""
    year = banner_year(user, today)
    return _drawn(user, year) if year is not None else None


def last_year_ready(user, today: datetime.date) -> dict | None:
    """Last year and a few of its posters while its recap waits to be made: an import's end says
    so.
    """
    year = _waiting(user, today.year - 1)
    return _drawn(user, year) if year is not None else None


def _drawn(user, year: int) -> dict:
    seen = (
        in_year(Watched.objects.filter(user=user), year)
        .exclude(movie__tmdb_poster_path="")
        .select_related("movie")
        .order_by(F("rating").desc(nulls_last=True), "-watched_date")
    )
    posters = []
    for viewing in seen[: BANNER_POSTERS * 4]:
        url = viewing.movie.poster_url_small
        if url not in posters:
            posters.append(url)
    return {"year": year, "posters": posters[:BANNER_POSTERS]}


def recap_years(user) -> set[int]:
    """The years ``user`` made a recap of, still shared."""
    if not user.is_authenticated:
        return set()
    return set(Recap.objects.filter(user=user).values_list("year", flat=True))


def picture_files(recap) -> list[tuple[str, str]]:
    """The recap's pictures and their files' names: the stories in reading order, then the post."""
    moments = recap.pictures.values_list("moment", flat=True)
    return [
        *(
            (moment, f"moviebuff-{recap.year}-{n}-{moment}.png")
            for n, moment in enumerate(moments, 1)
        ),
        (POST, f"moviebuff-{recap.year}.png"),
    ]


def picture_bytes(recap, moments: list[str]) -> dict[str, bytes]:
    """The PNG of each of ``moments`` the recap has."""
    found = {
        moment: bytes(png)
        for moment, png in recap.pictures.filter(moment__in=moments).values_list("moment", "png")
    }
    if POST in moments:
        found[POST] = bytes(Recap.objects.values_list("card", flat=True).get(pk=recap.pk))
    return found
