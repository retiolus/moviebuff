"""What a media server means by a season number and an episode number.

Two catalogues number one anime differently. Jellyfin reads ``s03e05`` off a file
named the way TheTVDB cuts the show, while TMDB often files the whole run as one
long season: to it, The Apothecary Diaries S03E05 is S01E53, and it answers that
it has no season 3 at all. Asking for those two numbers therefore finds nothing,
for every episode past the first season.

TMDB's editors publish the crossing, as an episode group named "Seasons", and that
is the only thing read here. It is never worked out by adding up seasons: the
library holding the file may be missing some, and a sum that comes out one short
files somebody's evening under an episode they have not seen. A series with no
such group, or with two that disagree, stays unplaced, which a member can read.
One Piece is the known case of that, numbered per season by Jellyfin and straight
through by TMDB with nothing published to say where one lands on the other.

Numbers TMDB holds as they stand are taken at their word, even where a group would
cross them elsewhere: Black Clover's S02E05 is an episode of TMDB's own second
season and also, in its "Seasons" group, S01E56. A media server does not say whose
numbering a file follows, so nothing here can tell those apart.

An answer found is kept as a :class:`~tv.models.TvSourceNumbering` row and read
first from then on, so the event taking a viewing back lands on the episode the one
logging it did, whatever TMDB has since added or edited.
"""

from __future__ import annotations

import re

from connectors.tmdb_connector import TMDbConnector

from .models import TMDB_SEASONS, TvEpisode, TvShow, TvSourceNumbering
from .selectors import Positional, resolve_subject
from .services import (
    TmdbUnreachable,
    ensure_episode,
    episode_numbers_on_tmdb,
    refresh_season_episodes,
    seasons_groups,
)

_SEASON_PART = re.compile(r"Season (\d+)", re.IGNORECASE)
_SPECIALS_PART = "specials"


def episode_at(
    *,
    show: TvShow,
    season_number: int,
    episode_number: int,
    connector: TMDbConnector | None = None,
) -> TvEpisode | None:
    """Return the episode these numbers mean, in TMDB's numbering or a media server's.

    Returns ``None`` when nothing says which episode this is, and raises
    :class:`~tv.services.TmdbUnreachable` when TMDB could not say, because that
    one is worth asking again and the other is not.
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


def episode_on_tmdb(
    *,
    show: TvShow,
    season_number: int,
    episode_number: int,
    connector: TMDbConnector | None = None,
) -> TvEpisode | None:
    """Return the episode TMDB itself numbers this way, reading it if it is new here.

    A season counts as current while it holds as many rows as it last said it had,
    and only a visit to the series' page updates that figure. So the episode that
    aired last night is missing from a season that looks complete, on exactly the
    series a member is keeping up with. The season is read again only once TMDB has
    confirmed it holds the episode, since a read rewrites every row of the season.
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
    # Both ends of the group's own statement have to hold: a number it gives that
    # now belongs to a different episode means one of the two has moved on.
    if episode is None or episode.tmdb_episode_id != tmdb_episode_id:
        return None
    remembered, _created = TvSourceNumbering.objects.get_or_create(
        episode=episode,
        ordering_scheme=TMDB_SEASONS,
        defaults={"season_number": season_number, "episode_number": episode_number},
    )
    # The group now puts under this slot an episode already remembered under
    # another. Moving the row would strand the viewing logged by that other slot.
    if (remembered.season_number, remembered.episode_number) != (season_number, episode_number):
        return None
    return episode


def _what_the_groups_name(show, slot, connector):
    """Return the one TMDB episode the "Seasons" groups put at ``slot``, if they agree."""
    answer = (_the_groups_places(show, connector) or {}).get(slot)
    return answer if _is_a_place(answer) else None


def _the_groups_places(show, connector) -> dict | None:
    """Return what the "Seasons" groups state, by season and position, or ``None`` if they differ.

    A group whose parts are cut some other way ("Season 3: Part 1") is not numbered
    the way a media server is, so it has no say. Two that are and differ anywhere
    have cut the series differently, so neither is believed about any of it, not
    even past the point where the shorter one stops.
    """
    named = {}
    for group in seasons_groups(show=show, connector=connector):
        for place, entry in (_seasons_in(group) or {}).items():
            statement = (entry.get("season_number"), entry.get("episode_number"), entry.get("id"))
            if named.setdefault(place, statement) != statement:
                return None
    return named


def _is_a_place(answer) -> bool:
    # Specials are out of the run a season counts: a group landing a numbered
    # episode on one is an edition's cut, not the same episode under another name.
    return answer is not None and all(isinstance(n, int) for n in answer) and answer[0] >= 1


def _seasons_in(group) -> dict | None:
    """Return a group's episodes by season and position, or ``None`` if it is not seasons.

    Every part has to be season N in position N, from 1 with none left out, and
    its episodes numbered from the first with no gap. Anything else is a cut that
    happens to use the word, and reading a position in it would be a guess.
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
