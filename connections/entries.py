"""The title an event names in this catalogue, found without ever guessing.

On a worker: a title nobody here holds yet is fetched from TMDB, and one whose numbers name
nothing here comes back unplaced, with a sentence saying so.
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
from movies.services import catalogue_movie
from tv.models import PROVIDER_IMDB as SHOW_IMDB
from tv.models import PROVIDER_TMDB as SHOW_TMDB
from tv.models import PROVIDER_TVDB as SHOW_TVDB
from tv.models import TvShow
from tv.numbering import episode_at
from tv.selectors import resolve_subject
from tv.services.catalogue import ensure_show

# What an event turned out to mean here, which is a shorter list than the verbs a
# media server has: it was watched, it was taken back, or it was graded. Read in
# :mod:`connections.ingest`, acted on below.
WATCH = "watch"
TAKE_BACK = "take back"
GRADE = "grade"


# --- Finding the title in this catalogue -------------------------------------


def subject_of(watch):
    """Return what this catalogue calls the thing that was watched, and why it could not.

    Reaching TMDB for a title nobody here holds is legitimate: this runs on a
    worker, never inside a request. What it must not do is guess. A title matched
    by its name would file somebody's evening under a film they have never seen,
    and a row saying plainly that nothing here answers to it is worth more to them
    than a wrong one nobody notices.
    """
    if watch.is_movie:
        return _film(watch.ids), str(_("Nothing in this catalogue answers to that movie."))
    if watch.item_kind == EPISODE_ITEM:
        return _episode(watch), str(_("Nothing in this catalogue answers to that episode."))
    if watch.item_kind == SERIES_ITEM:
        return _series(watch.ids), str(_("Nothing in this catalogue answers to that series."))
    if watch.item_kind == SEASON_ITEM:
        # A season travels with its own numbers and without its series', since the
        # payload only carries a series beside an episode. Its numbers are in a
        # catalogue's season space rather than its show space, so reading one as
        # the other would file this under whichever unrelated series happened to
        # share the figure. Nothing is lost by refusing: marking a season on a
        # media server marks its episodes too, and those arrive as events of their
        # own, each of which says which series it belongs to.
        return None, str(_("A season on its own does not say which series it belongs to."))
    return None, str(_("This server has no shelf for that kind of item."))


def _film(ids):
    """Return the film these numbers name, cataloguing it from TMDB if it is new."""
    tmdb_id = _number(ids.get("tmdb"))
    movie = resolve_movie(FILM_TMDB, tmdb_id) or resolve_movie(FILM_IMDB, ids.get("imdb"))
    if movie is not None:
        return movie
    # Fetched rather than refused: a member's own library is full of films nobody
    # on this server has opened a page for yet. Only the TMDB number can do it —
    # an IMDb id finds what is already here and catalogues nothing.
    return catalogue_movie(tmdb_id) if tmdb_id else None


def _series(ids):
    """Return the show these numbers name, ingesting it from TMDB if it is new."""
    tmdb_id = _number(ids.get("tmdb"))
    for provider, value in (
        (SHOW_TMDB, tmdb_id),
        (SHOW_TVDB, ids.get("tvdb")),
        (SHOW_IMDB, ids.get("imdb")),
    ):
        subject = resolve_subject(provider, value)
        # Taken only when it is a show. The secondary table holds seasons and
        # episodes under providers of their own, and a number landing on one of
        # those is not the series this event was about.
        if isinstance(subject, TvShow):
            return subject
    return ensure_show(tmdb_id) if tmdb_id else None


def _episode(watch):
    """Return the canonical episode an event names, opening its season if need be.

    Reached through the series and the two numbers rather than through the
    episode's own ids, and that is not a shortcut passed over. A media server
    numbers an episode in whichever catalogue happened to scan it, in an id space
    of its own; the same figure read as a series id would land on an unrelated
    show. The series is the one identity both sides agree on, and the numbers
    beside it are what this catalogue already resolves an episode by, in whichever
    of the two numberings they turn out to be — see :mod:`tv.numbering`.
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
