"""Utilities for handling remote ActivityPub movie activities.

ActivityStreams 2.0 Core §3.3 allows objects to be extended with
application-specific properties.  ``parse_remote_movie_activity`` validates
and extracts the MovieBuff extension.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from django.conf import settings
from django.urls import reverse

# The movie page every MovieBuff server serves, as its notes spell it.
MOVIE_PATH = re.compile(r"^/movies/details/(?P<id>\d+)/?$")

_HREF = re.compile(r'href="([^"]*)"')


def _local_host() -> str:
    """Return the host this server answers for."""
    return (urlparse(settings.ACTIVITYPUB_DOMAIN).hostname or "").lower()


def is_local_iri(iri: str | None) -> bool:
    """Whether an address names something this server published.

    What separates a post we hold the original of from one we hold a copy of,
    and so what decides whether it has a second address to be read at.
    """
    if not iri:
        return False
    return (urlparse(iri).hostname or "").lower() == _local_host()


def local_movie_id(url: str | None) -> int | None:
    """Return the movie ``url`` names, but only when this server serves it.

    Every instance numbers its movies its own way, so the same path on a peer
    names a different movie here. A foreign URL therefore yields nothing rather
    than a plausible wrong answer.
    """
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host and host != _local_host():
        return None
    match = MOVIE_PATH.match(parsed.path)
    if not match:
        return None
    try:
        return int(match.group("id"))
    except ValueError:  # pragma: no cover - the pattern only matches digits
        return None


def local_movie_url(movie_id: int) -> str:
    """Return the absolute address this server serves a film at.

    The one place that address is spelled, so that what a merge leaves behind as
    an alias and what a lookup goes looking for cannot drift apart.
    """
    from fedi.utils import absolute_url

    return absolute_url(reverse("movie_details", args=[movie_id]))


def local_movie(movie_id: int | None):
    """Return the film this server serves at ``movie_id``, following a merge.

    An id is not gone just because its row is: a film folded into another leaves
    its own page behind as an alias, so an address that stopped naming a row
    still names the film that row became. Everything resolving one of our own
    movie addresses goes through here, so a merge costs nobody their marks.
    """
    from movies.models import Movie, MovieAlias

    if movie_id is None:
        return None
    movie = Movie.objects.filter(pk=movie_id).first()
    if movie is not None:
        return movie
    alias = (
        MovieAlias.objects.filter(url=local_movie_url(movie_id))
        .select_related("movie")
        .first()
    )
    return alias.movie if alias is not None else None


def local_movie_id_in(html: str | None) -> int | None:
    """Return the movie a note of ours links to, from the first matching link."""
    for href in _HREF.findall(html or ""):
        movie_id = local_movie_id(href)
        if movie_id is not None:
            return movie_id
    return None


def localize_movie_links(html: str, movie_path: str) -> str:
    """Point a note's movie links at this server's page for the same movie.

    A peer writes its own address into the note it publishes. Once both servers
    agree on which movie is meant, following that link has no reason to leave the
    site the reader is on.
    """
    if not html or not movie_path:
        return html

    def swap(match: re.Match) -> str:
        if MOVIE_PATH.match(urlparse(match.group(1)).path):
            return f'href="{movie_path}"'
        return match.group(0)

    return _HREF.sub(swap, html)


def parse_remote_movie_activity(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Parse a remote movie activity payload.

    Returns a dict with keys ``type`` (``"Watched"`` or ``"AddedToWatchList"``),
    ``movie_id`` (TMDb identifier if available), ``rating`` and ``review`` when
    the custom ``movie`` extension is present.  If the payload does not contain
    a valid movie activity the function returns ``None``.
    """
    obj = payload.get("object")
    if not isinstance(obj, dict):
        return None

    movie = obj.get("movie")
    if not isinstance(movie, dict):
        # ActivityStreams 2.0 Core §3.3 – extensions MUST be objects when
        # using object properties such as ``movie``.
        return None

    movie_id = movie.get("tmdb_id") or movie.get("imdb_id")
    content = (obj.get("content") or "").lower()
    activity_type: Optional[str] = None
    if "watched" in content:
        activity_type = "Watched"
    elif "watchlist" in content or "added" in content:
        activity_type = "AddedToWatchList"

    if activity_type is None:
        return None

    return {
        "type": activity_type,
        "movie_id": movie_id,
        "rating": obj.get("rating"),
        "review": obj.get("review"),
    }
