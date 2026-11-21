"""Resolve a TV page address to the local subject it names — this host only.

The TV analogue of the movie half of :mod:`fedi.utils_remote`. Every instance
numbers its catalogue its own way, so the same path on a peer names a different
show here; a foreign address therefore yields nothing rather than a plausible
wrong answer, and identity travels through the ``tv`` extension instead.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from fedi.utils_remote import _local_host
from tv.models import TvEpisode, TvSeason, TvShow

# The three pages a MovieBuff server serves for a series, as its notes spell them.
# Numbers past what a row can hold name no row, and Python refuses the longest.
SEASON_PATH = re.compile(r"^/tv/show/(?P<show>\d{1,18})/season/(?P<number>\d{1,18})/?$")
SHOW_PATH = re.compile(r"^/tv/show/(?P<id>\d{1,18})/?$")
EPISODE_PATH = re.compile(r"^/tv/episode/(?P<id>\d{1,18})/?$")


def _local_path(url: str | None) -> str | None:
    """Return the path of ``url`` when it is an address of this server's, else ``None``."""
    if not url or not isinstance(url, str):
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host and host != _local_host():
        return None
    return parsed.path


def local_tv_subject(url: str | None):
    """Return the show, season or episode ``url`` names, when this server serves it."""
    path = _local_path(url)
    if path is None:
        return None

    match = SEASON_PATH.match(path)
    if match:
        return TvSeason.objects.filter(
            show_id=int(match.group("show")), season_number=int(match.group("number"))
        ).first()
    match = SHOW_PATH.match(path)
    if match:
        return TvShow.objects.filter(id=int(match.group("id"))).first()
    match = EPISODE_PATH.match(path)
    if match:
        return TvEpisode.objects.filter(id=int(match.group("id"))).first()
    return None
