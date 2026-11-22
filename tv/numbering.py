"""What a media server means by a season and an episode number, crossed by TMDB's "Seasons" group.

Never by summing seasons (a library may lack some); numbers TMDB holds are taken as they are.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass

from connectors.tmdb_connector import TMDbConnector

from .models import TMDB_SEASONS, TvEpisode, TvSeason, TvShow, TvSourceNumbering
from .selectors import Positional, resolve_subject
from .services.catalogue import (
    TmdbUnreachable,
    ensure_episode,
    ensure_season,
    episode_numbers_on_tmdb,
    refresh_season_episodes,
    seasons_groups,
)

_SEASON_PART = re.compile(r"Season (\d+)", re.IGNORECASE)
_SPECIALS_PART = "specials"


@dataclass(frozen=True)
class Stretch:
    """Where a media server's season sits on TMDB: ``offset`` episodes into ``season``.

    ``certain`` is false when this is the best reading, not the only one.
    """

    season: TvSeason
    offset: int = 0
    certain: bool = True


def episode_at(
    *,
    show: TvShow,
    season_number: int,
    episode_number: int,
    connector: TMDbConnector | None = None,
) -> TvEpisode | None:
    """Return the episode these numbers mean, in TMDB's numbering or a media server's.

    ``None`` when nothing says; raises :class:`~tv.services.catalogue.TmdbUnreachable`.
    """
    known = resolve_subject(
        positional=Positional(show, TMDB_SEASONS, season_number, episode_number)
    )
    if known is not None:
        return known
    episode = episode_on_tmdb(
        show=show,
        season_number=season_number,
        episode_number=episode_number,
        connector=connector,
    )
    if episode is not None:
        return episode
    return _placed_by_seasons_group(show, season_number, episode_number, connector)


def stretch_at(
    *,
    show: TvShow,
    season_number: int,
    episode_numbers: Collection[int],
    total: int = 0,
    connector: TMDbConnector | None = None,
) -> Stretch | None:
    """Return where a media server's season lands on TMDB, given what it counted.

    A season TMDB holds at that size is taken at its word; unplaced ones are offered uncertainly.
    """
    wanted = set(episode_numbers)
    own = ensure_season(show, season_number, connector=connector)
    if own is not None and _fits(_episodes_of(own).keys(), wanted, total):
        return Stretch(own)
    # Asked, not read off the rows: they may lack last night's episode.
    on_tmdb = episode_numbers_on_tmdb(show=show, season_number=season_number, connector=connector)
    if on_tmdb and _fits(on_tmdb, wanted, total):
        return Stretch(_season_holding(show, season_number, on_tmdb, connector))
    places = _the_groups_places(show, connector) or {}
    stated = _stretch_stated(show, season_number, wanted, total, on_tmdb, places, connector)
    if stated is not None or not on_tmdb & wanted:
        return stated
    for number in wanted:
        place = places.get((season_number, number))
        if place is not None and place[:2] != (season_number, number):
            return None
    return Stretch(_season_holding(show, season_number, on_tmdb, connector), certain=False)


def _fits(held, wanted, total) -> bool:
    return held >= wanted and len(held) >= total


def _stretch_stated(show, season_number, wanted, total, on_tmdb, places, connector):
    """Return the one run of one TMDB season the groups put these numbers on, if they do.

    Certain only if the size agrees too: a bigger season is not that part.
    """
    stated = {number: places.get((season_number, number)) for number in wanted}
    if not stated or not all(_is_a_place(place) for place in stated.values()):
        return None
    first = min(stated)
    canonical_season, canonical_first, _id = stated[first]
    offset = canonical_first - first
    if offset < 0 or any(
        place[:2] != (canonical_season, number + offset) for number, place in stated.items()
    ):
        return None
    expected = {number + offset: place[2] for number, place in stated.items()}
    season = _season_holding(show, canonical_season, expected, connector)
    held = _episodes_of(season)
    if any(held.get(number) != tmdb_id for number, tmdb_id in expected.items()):
        return None
    size = sum(1 for part, _position in places if part == season_number)
    exact = total == size if on_tmdb & wanted else total <= size
    return Stretch(season, offset, certain=exact)


def _season_holding(show, season_number, numbers, connector):
    """Return a season, read again if its rows are short of these numbers."""
    season = ensure_season(show, season_number, connector=connector)
    if not _episodes_of(season).keys() >= set(numbers):
        season = refresh_season_episodes(show, season_number, connector=connector)
        if season is None:
            raise TmdbUnreachable
    return season


def _episodes_of(season) -> dict:
    """Return a season's TMDB episode ids by number, and none for no season."""
    if season is None:
        return {}
    return dict(season.episodes.values_list("episode_number", "tmdb_episode_id"))


def episode_on_tmdb(
    *,
    show: TvShow,
    season_number: int,
    episode_number: int,
    connector: TMDbConnector | None = None,
) -> TvEpisode | None:
    """Return the episode TMDB itself numbers this way, reading it if it is new here.

    A season looks current until its count updates: read again once TMDB confirms the episode.
    """
    episode = ensure_episode(show, season_number, episode_number, connector=connector)
    if episode is not None:
        return episode
    held = episode_numbers_on_tmdb(show=show, season_number=season_number, connector=connector)
    if episode_number not in held:
        return None
    season = refresh_season_episodes(show, season_number, connector=connector)
    if season is None:
        raise TmdbUnreachable
    return season.episodes.filter(episode_number=episode_number).first()


def _placed_by_seasons_group(show, season_number, episode_number, connector):
    """Read the crossing off TMDB and remember it, or return ``None`` if it is not certain."""
    named = _what_the_groups_name(show, (season_number, episode_number), connector)
    if named is None:
        return None
    canonical_season, canonical_episode, tmdb_episode_id = named
    episode = episode_on_tmdb(
        show=show,
        season_number=canonical_season,
        episode_number=canonical_episode,
        connector=connector,
    )
    # Both ends of the group's statement must hold: a number now on another episode means one moved.
    if episode is None or episode.tmdb_episode_id != tmdb_episode_id:
        return None
    remembered, _created = TvSourceNumbering.objects.get_or_create(
        episode=episode,
        ordering_scheme=TMDB_SEASONS,
        defaults={"season_number": season_number, "episode_number": episode_number},
    )
    # The group puts here an episode remembered elsewhere: moving the row strands its viewing.
    if (remembered.season_number, remembered.episode_number) != (season_number, episode_number):
        return None
    return episode


def _what_the_groups_name(show, slot, connector):
    """Return the one TMDB episode the "Seasons" groups put at ``slot``, if they agree."""
    answer = (_the_groups_places(show, connector) or {}).get(slot)
    return answer if _is_a_place(answer) else None


def _the_groups_places(show, connector) -> dict | None:
    """Return what the "Seasons" groups state, by season and position, or ``None`` if they differ.

    A group cut another way ("Season 3: Part 1") has no say; two that differ are both ignored.
    """
    named = {}
    for group in seasons_groups(show=show, connector=connector):
        for place, entry in (_seasons_in(group) or {}).items():
            statement = (entry.get("season_number"), entry.get("episode_number"), entry.get("id"))
            if named.setdefault(place, statement) != statement:
                return None
    return named


def _is_a_place(answer) -> bool:
    # Specials are out of the run: a group landing a numbered episode on one is an edition's cut.
    return answer is not None and all(isinstance(n, int) for n in answer) and answer[0] >= 1


def _seasons_in(group) -> dict | None:
    """Return a group's episodes by season and position, or ``None`` if it is not seasons.

    Season N in position N from 1, episodes numbered from 1 with no gap: anything else is a guess.
    """
    table = {}
    numbers = []
    for part in group.get("groups") or []:
        name = (part.get("name") or "").strip()
        order = part.get("order")
        if order == 0 and name.casefold() == _SPECIALS_PART:
            continue
        matched = _SEASON_PART.fullmatch(name)
        if matched is None or int(matched[1]) != order:
            return None
        numbers.append(order)
        entries = part.get("episodes") or []
        by_position = {entry.get("order"): entry for entry in entries}
        if set(by_position) != set(range(len(entries))):
            return None
        for position, entry in by_position.items():
            table[(order, position + 1)] = entry
    return table if sorted(numbers) == list(range(1, len(numbers) + 1)) else None
