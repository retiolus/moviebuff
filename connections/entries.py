"""The title an event names in this catalogue, found without ever guessing.

On a worker: an unknown title is fetched from TMDB; numbers naming nothing come back unplaced.
"""

from __future__ import annotations

from datetime import timedelta

from django.utils.translation import gettext_lazy as _

from connectors.plugin_payload import (
    EPISODE_ITEM,
    SEASON_ITEM,
    SERIES_ITEM,
)
from movies.models import PROVIDER_IMDB as FILM_IMDB
from movies.models import PROVIDER_TMDB as FILM_TMDB
from movies.selectors import resolve_movie
from movies.services import catalogue_movie, read_whole
from tv.models import PROVIDER_IMDB as SHOW_IMDB
from tv.models import PROVIDER_TMDB as SHOW_TMDB
from tv.models import PROVIDER_TVDB as SHOW_TVDB
from tv.models import TvShow
from tv.numbering import episode_at
from tv.selectors import resolve_subject
from tv.services.catalogue import ensure_show

# What an event means here, of all a media server's verbs: watched, taken back, or graded.
WATCH = "watch"
TAKE_BACK = "take back"
GRADE = "grade"


def subject_of(watch):
    """Return what this catalogue calls the thing that was watched, and why it could not.

    Never matches by name: a wrong film unnoticed is worse than an unplaced event.
    """
    if watch.is_movie:
        return _film(watch.ids), str(_("Nothing in this catalogue answers to that movie."))
    if watch.item_kind == EPISODE_ITEM:
        return _episode(watch), str(_("Nothing in this catalogue answers to that episode."))
    if watch.item_kind == SERIES_ITEM:
        return _series(watch.ids), str(_("Nothing in this catalogue answers to that series."))
    if watch.item_kind == SEASON_ITEM:
        # A season's numbers are in a season id space, not its show's: read as the other they file
        # it under an unrelated series. Refused; its episodes arrive naming the series.
        return None, str(_("A season on its own does not say which series it belongs to."))
    return None, str(_("MovieBuff has no shelf for that kind of item."))


def _film(ids):
    """Return the film these numbers name, cataloguing it from TMDB if it is new."""
    tmdb_id = _number(ids.get("tmdb"))
    movie = resolve_movie(FILM_TMDB, tmdb_id) or resolve_movie(FILM_IMDB, ids.get("imdb"))
    if movie is None and tmdb_id:
        # Fetched: a member's library is full of films nobody here has opened. Only the TMDB
        # number can catalogue; an IMDb id finds what is here.
        movie = catalogue_movie(tmdb_id)
    return read_whole(movie) if movie is not None else None


def _series(ids):
    """Return the show these numbers name, ingesting it from TMDB if it is new."""
    tmdb_id = _number(ids.get("tmdb"))
    for provider, value in (
        (SHOW_TMDB, tmdb_id),
        (SHOW_TVDB, ids.get("tvdb")),
        (SHOW_IMDB, ids.get("imdb")),
    ):
        subject = resolve_subject(provider, value)
        # Only a show: the secondary table holds seasons and episodes under their own providers.
        if isinstance(subject, TvShow):
            return subject
    return ensure_show(tmdb_id) if tmdb_id else None


def _episode(watch):
    """Return the canonical episode an event names, opening its season if need be.

    Through the series and two numbers: a server's episode ids live in its scanner's id space.
    """
    show = _series(watch.series_ids)
    if show is None or watch.season_number is None or watch.episode_number is None:
        return None
    return episode_at(
        show=show, season_number=watch.season_number, episode_number=watch.episode_number
    )


def _number(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


# How far apart a media server may stamp the episodes of one mark, and send them.
BURST_SPREAD = timedelta(minutes=1)
ARRIVAL_SPREAD = timedelta(minutes=10)


def together(one, other) -> bool:
    """Whether two plays were stamped by one mark."""
    if one is None or other is None:
        return one is other
    return abs(one - other) <= BURST_SPREAD
