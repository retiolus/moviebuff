"""Turn a Tautulli history (its API's ``get_history`` answer) into entries.

A history naming several accounts is refused: nothing says which one is the member's.
"""

from __future__ import annotations

import json
import re

from django.utils.translation import gettext_lazy as _

from . import Entry, Refused, values
from .ledger import Ledger, Work, crowded

# Stops a stream that is not a file; the upload's own cap is far below.
MAX_BYTES = 64 * 1024 * 1024

# Tautulli's status for a play past its owner's threshold (85 % by default), out of 0, 0.5 and 1.
WATCHED = 1

MAX_SEASON = 1000
MAX_EPISODE = 100_000

# Only Plex's older agents write catalogue numbers (``com.plexapp.agents.imdb://tt0111161``);
# the newer one writes ``plex://movie/…``.
_AGENT_GUID = re.compile(r"com\.plexapp\.agents\.(imdb|themoviedb|thetvdb)://([^/?]+)")
_AGENT_PROVIDER = {"imdb": "imdb", "themoviedb": "tmdb", "thetvdb": "tvdb"}


def read(fileobj) -> list[Entry] | None:
    """Return one entry per title the history names, or ``None`` if it is not one."""
    rows = _rows(fileobj)
    if rows is None:
        return None
    people = {values.ident(row.get("user_id")) or values.ident(row.get("user")) for row in rows}
    if len(people - {""}) > 1:
        raise Refused(
            _(
                "That history holds several people's plays. Add &user= and your Plex "
                "username to the address, and save it again."
            )
        )
    plays = [row for row in rows if _watched(row)]
    busy = crowded(values.epoch_day(row.get("date")) for row in plays)
    ledger = Ledger()
    for row in plays:
        logged = values.epoch_day(row.get("date"))
        day = None if logged in busy else logged
        kind = row.get("media_type")
        if kind == "movie":
            play = str(values.number(row.get("row_id"), 2**62) or "")
            ledger.watch_film(_film(row), play, day, logged=logged)
        elif kind == "episode":
            ledger.watch_episode(
                _series(row),
                values.number(row.get("parent_media_index"), MAX_SEASON),
                values.number(row.get("media_index"), MAX_EPISODE),
                day,
                logged=logged,
            )
    return ledger.entries()


def _rows(fileobj) -> list[dict] | None:
    """Return the rows of the API's answer, its table or a bare list, or ``None``."""
    try:
        body = fileobj.read(MAX_BYTES + 1)
    except OSError:
        return None
    if len(body) > MAX_BYTES:
        return None
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    if isinstance(payload, dict) and isinstance(payload.get("response"), dict):
        response = payload["response"]
        if response.get("result") not in (None, "success"):
            return None
        payload = response.get("data")
    if isinstance(payload, dict):
        payload = payload.get("data")
    if not isinstance(payload, list):
        return None
    rows = values.rows(payload)
    if payload and not any("media_type" in row for row in rows):
        return None
    return rows


def _watched(row) -> bool:
    try:
        return float(row.get("watched_status")) >= WATCHED
    except (TypeError, ValueError):
        return False


def _film(row) -> Work | None:
    """Name a film by its catalogue number, else its title: Tautulli's key changes on a rescan."""
    title = values.ident(row.get("title"))
    year = values.year(row.get("year"))
    ids = _ids(row.get("guid"))
    key = next((f"{provider}:{value}" for provider, value in ids.items()), "")
    if not key and title:
        key = f"{title.casefold()}|{year or ''}"
    return Work(key=key, title=title, year=year, ids=ids) if key else None


def _series(row) -> Work | None:
    """Name a series by its number when an older agent wrote one, by title and Plex's key otherwise.

    No year: the row's is the episode's. An IMDb guid names the episode alone.
    """
    title = values.ident(row.get("grandparent_title"))
    if not title:
        return None
    ids = {key: value for key, value in _ids(row.get("guid")).items() if key != "imdb"}
    named = next((f"{provider}:{value}" for provider, value in sorted(ids.items())), "")
    key = named or f"{title.casefold()}|{values.ident(row.get('grandparent_rating_key'))}"
    return Work(key=key, title=title, ids=ids)


def _ids(guid) -> dict:
    found = {}
    for agent, value in _AGENT_GUID.findall(guid if isinstance(guid, str) else ""):
        provider = _AGENT_PROVIDER[agent]
        if value and len(value) <= 64:
            found.setdefault(provider, value)
    return found
