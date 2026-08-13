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
SEASON_PATH = re.compile(r"^/tv/show/(?P<show>\d+)/season/(?P<number>\d+)/?$")
SHOW_PATH = re.compile(r"^/tv/show/(?P<id>\d+)/?$")
EPISODE_PATH = re.compile(r"^/tv/episode/(?P<id>\d+)/?$")

_HREF = re.compile(r'href="([^"]*)"')


def local_tv_subject(url: str | None):
    """Return the show, season or episode ``url`` names, when this server serves it."""
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host and host != _local_host():
        return None
    path = parsed.path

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


def localize_tv_links(html: str, subject_path: str) -> str:
    """Point a note's TV links at this server's page for the same subject."""
    if not html or not subject_path:
        return html

    def swap(match: re.Match) -> str:
        path = urlparse(match.group(1)).path
        if SEASON_PATH.match(path) or SHOW_PATH.match(path) or EPISODE_PATH.match(path):
            return f'href="{subject_path}"'
        return match.group(0)

    return _HREF.sub(swap, html)
