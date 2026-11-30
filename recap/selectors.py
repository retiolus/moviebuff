"""Who is told, and when, that their recap of a year is ready."""

from __future__ import annotations

import datetime

from django.db.models import F

from moviebuff.year_review import FEWEST_VIEWINGS, bounds, titles_seen_in
from movies.models import Watched

from .models import BannerDismissal, Recap

# The month a year's recap is announced in, while it can still be made again.
ANNOUNCED_IN = 1


def banner_year(user, today: datetime.date) -> int | None:
    """The year whose recap ``user`` is told about on every page, or ``None``.

    Only in January, with enough viewings, until they close the banner or make the recap.
    """
    if not user.is_authenticated or today.month != ANNOUNCED_IN:
        return None
    year = today.year - 1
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
    if year is None:
        return None
    start, end = bounds(year)
    seen = (
        Watched.objects.filter(user=user, watched_date__gte=start, watched_date__lt=end)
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
