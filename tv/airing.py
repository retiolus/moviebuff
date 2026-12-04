"""When an episode is out: the one rule every count, list and tick box reads."""

from __future__ import annotations

import datetime
from collections.abc import Iterable
from dataclasses import dataclass

from .models import TvEpisode, TvSeason

# TMDB's word for a series with nothing more to come.
FINISHED = ("Ended", "Canceled")


def season_out(air_date, show_status, day) -> bool:
    """Whether a season is out on ``day``; an undated one only once its series has ended.

    A series TMDB gave no status counts as ended: nothing says more is coming.
    """
    if air_date is None:
        return not show_status or show_status in FINISHED
    return air_date <= day


def episodes_out(air_dates: Iterable, season_is_out: bool, day) -> list[bool]:
    """Whether each of a season's episodes, in airing order, is out on ``day``.

    A dated episode is out on its day; an undated one with its season, never past one still to air.
    """
    flags = []
    for air_date in air_dates:
        out = air_date <= day if air_date is not None else season_is_out
        season_is_out = season_is_out and out
        flags.append(out)
    return flags


def episode_out(episode: TvEpisode, day: datetime.date) -> bool:
    """Whether one episode is out on ``day``; an undated one reads its season."""
    if episode.air_date is not None:
        return episode.air_date <= day
    season = episode.season
    before = season.episodes.filter(episode_number__lt=episode.episode_number).values_list(
        "air_date", flat=True
    )
    is_out = season_out(season.air_date, season.show.status, day)
    return episodes_out([*before, None], is_out, day)[-1]


def season_started(season: TvSeason, day: datetime.date) -> bool:
    """Whether a season is out on ``day``, or one of its episodes is."""
    if season_out(season.air_date, season.show.status, day):
        return True
    return season.air_date is None and season.episodes.filter(air_date__lte=day).exists()


def seasons_started(seasons, day: datetime.date) -> set[int]:
    """The ids of ``seasons`` that :func:`season_started` says are out on ``day``."""
    rows = list(seasons.values_list("id", "air_date", "show__status"))
    started = {pk for pk, air_date, status in rows if season_out(air_date, status, day)}
    undated = [pk for pk, air_date, _ in rows if air_date is None and pk not in started]
    if undated:
        started.update(
            TvEpisode.objects.filter(season__in=undated, air_date__lte=day).values_list(
                "season_id", flat=True
            )
        )
    return started


@dataclass(frozen=True)
class Aired:
    """What of some seasons is out on a day: catalogued episodes, and those TMDB counts beyond.

    ``unread``: the seasons out with none of their episodes catalogued yet.
    """

    episodes: frozenset[int]
    uncatalogued: dict[int, int]
    unread: frozenset[int]

    @property
    def count(self) -> int:
        return len(self.episodes) + sum(self.uncatalogued.values())


def aired_by(seasons, day: datetime.date) -> Aired:
    """Read what of ``seasons`` is out on ``day``, in two queries.

    Episodes TMDB counts but nobody catalogued come last: out with their season, past the rest.
    """
    rows = list(seasons.values_list("id", "air_date", "episode_count", "show__status"))
    dates: dict[int, list] = {}
    for pk, season_id, air_date in (
        TvEpisode.objects.filter(season__in=[row[0] for row in rows])
        .order_by("season_id", "episode_number")
        .values_list("pk", "season_id", "air_date")
    ):
        dates.setdefault(season_id, []).append((pk, air_date))
    out: set[int] = set()
    uncatalogued = {}
    unread = set()
    for season_id, air_date, declared, status in rows:
        catalogued = dates.get(season_id, [])
        is_out = season_out(air_date, status, day)
        flags = episodes_out([date for _, date in catalogued], is_out, day)
        out.update(pk for (pk, _), flag in zip(catalogued, flags, strict=True) if flag)
        if is_out and all(flags) and declared > len(catalogued):
            uncatalogued[season_id] = declared - len(catalogued)
            if not catalogued:
                unread.add(season_id)
    return Aired(frozenset(out), uncatalogued, frozenset(unread))
