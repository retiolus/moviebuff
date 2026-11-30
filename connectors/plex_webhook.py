"""Read a Plex Media Server webhook, and say it in the Jellyfin plugin's document.

Only ``user: true`` says the account holder watched: the account named in the payload is no help.
"""

from __future__ import annotations

import json
import re

from connectors.plugin_payload import VERSION

SCROBBLE = "media.scrobble"
RATE = "media.rate"

# What each event is called in the document, and the only events kept.
SAID = {SCROBBLE: "watched", RATE: "rated"}

KINDS = {"movie": "Movie", "episode": "Episode", "show": "Series", "season": "Season"}

# How an older server's agents name a title.
_LEGACY = re.compile(
    r"^com\.plexapp\.agents\.(?P<agent>imdb|themoviedb|thetvdb)://(?P<id>[^/?]+)"
    r"(?:/(?P<season>\d+)(?:/(?P<episode>\d+))?)?"
)
_LEGACY_PROVIDER = {"imdb": "imdb", "themoviedb": "tmdb", "thetvdb": "tvdb"}
_PLEX = re.compile(r"^plex://(?:movie|show|season|episode)/(?P<id>[0-9a-f]{8,40})$")
_GUID = re.compile(r"^(?P<provider>imdb|tmdb|tvdb)://(?P<id>[A-Za-z0-9]{1,20})$")


def payload_of(raw) -> dict | None:
    """Return the JSON a webhook carried in its ``payload`` part, or ``None``."""
    if isinstance(raw, bytes | bytearray):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def worth_keeping(payload: dict) -> bool:
    """Whether a webhook is one this server acts on: the holder's own scrobble or rating."""
    return payload.get("event") in SAID and payload.get("user") is True


def holder_name(payload: dict) -> str:
    """The name Plex gives the account a kept webhook belongs to."""
    title = _mapping(payload.get("Account")).get("title")
    return title[:120] if isinstance(title, str) else ""


def document(payload: dict, *, holder_id: str, holder_name: str = "") -> dict:
    """Say a kept webhook as MovieBuff's plugin would, on behalf of ``holder_id``."""
    item = _mapping(payload.get("Metadata"))
    kind = KINDS.get(str(item.get("type") or ""), "")
    legacy = _legacy(item.get("guid"))
    said = {
        "type": kind,
        "name": _text(item.get("title")),
        "year": _number(item.get("year")),
        "provider_ids": {**legacy["own"], **_guids(item)},
    }
    if kind == "Episode":
        said["season"] = _number(item.get("parentIndex"))
        said["episode"] = _number(item.get("index"))
        said["series"] = {
            "name": _text(item.get("grandparentTitle")),
            "provider_ids": {**legacy["series"], **_plex(item.get("grandparentGuid"))},
        }
    elif kind == "Season":
        said["season"] = _number(item.get("index"))
        said["series"] = {
            "name": _text(item.get("parentTitle")),
            "provider_ids": {**legacy["series"], **_plex(item.get("parentGuid"))},
        }
    return {
        "version": VERSION,
        "event": SAID.get(payload.get("event"), ""),
        "user_id": holder_id,
        "user_name": holder_name,
        "item": said,
        "state": {
            "played": True if payload.get("event") == SCROBBLE else None,
            # A finished play carries the item's old grade, which the ratings switch must keep out.
            "rating": _rating(payload, item) if payload.get("event") == RATE else None,
            "played_at": None,
        },
    }


def numbers(guids) -> dict:
    """Return the catalogue numbers in a list of Plex ``Guid`` entries, keyed by provider."""
    found: dict[str, str] = {}
    for guid in guids if isinstance(guids, list) else []:
        matched = _GUID.match(str(_mapping(guid).get("id") or ""))
        if matched:
            found.setdefault(matched["provider"], matched["id"])
    return found


def _guids(item) -> dict:
    """The catalogue numbers a newer agent lists, and Plex's own beside them."""
    return {**_plex(item.get("guid")), **numbers(item.get("Guid"))}


def _plex(value) -> dict:
    matched = _PLEX.match(value) if isinstance(value, str) else None
    return {"plex": matched["id"]} if matched else {}


def _legacy(value) -> dict:
    """Read an older agent's guid: a film's own number, or an episode's series (then its place)."""
    matched = _LEGACY.match(value) if isinstance(value, str) else None
    if not matched:
        return {"own": {}, "series": {}}
    number = {_LEGACY_PROVIDER[matched["agent"]]: matched["id"]}
    if matched["season"] is not None:
        return {"own": {}, "series": number}
    return {"own": number, "series": {}}


def _rating(payload, item):
    """The grade out of ten, from the event or from the item, as Plex writes it."""
    for value in (payload.get("rating"), item.get("userRating")):
        if isinstance(value, int | float) and not isinstance(value, bool):
            return value
    return None


def _number(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text(value) -> str:
    return value[:255] if isinstance(value, str) else ""


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}
