"""Where a member reads their own media server, and how to open a title on it.

Never dialled, so judged only as an ``href`` target, not by the fetch guard.
"""

from __future__ import annotations

from urllib.parse import urlencode, urlsplit, urlunsplit

from .selectors import browsable_for

# Schemes that navigate, as against those that execute (``javascript:`` in an href runs as the
# member).
BROWSE_SCHEMES = ("http", "https")

# Caps a string that arrives from outside: a plugin says where a code was spent from.
MAX_URL = 200

# The web client, not a plugin endpoint: a bare navigation carries no token, and an anonymous
# endpoint saying whether a film is in a library is an index of it. The member is signed in there.
OPEN_PATH = "/web/index.html"

# What the script on the other side reads to know this is not an ordinary visit.
OPEN_PARAM = "moviebuff_open"

MOVIE = "movie"
SHOW = "show"
SEASON = "season"
EPISODE = "episode"


def safe_browse_url(said: str) -> str:
    """Return the address as it can be linked to, or ``""`` if it cannot be.

    Query and fragment are dropped: it is a base for :func:`open_link` to append to.
    """
    said = (said or "").strip()
    if not said or len(said) > MAX_URL:
        return ""
    parts = urlsplit(said)
    if parts.scheme not in BROWSE_SCHEMES or not parts.hostname:
        return ""
    # Credentials in an address are refused whole, not stripped: silently changing it is worse.
    if parts.username or parts.password:
        return ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def open_link(browse_url: str, kind: str, *, title="", ids=None, season=None, episode=None):
    """Return the link that opens one title on a member's own server, or ``None``.

    Seasons and episodes go by their show's numbers: TMDB gives a season no dereferenceable id.
    """
    base = safe_browse_url(browse_url)
    numbers = {name: value for name, value in (ids or {}).items() if value}
    if not base or kind not in (MOVIE, SHOW, SEASON, EPISODE) or not numbers:
        return None
    asked = {OPEN_PARAM: kind, **{name: str(value) for name, value in numbers.items()}}
    if season is not None:
        asked["season"] = str(season)
    if episode is not None:
        asked["episode"] = str(episode)
    # Sent so the far side can name what it could not find.
    if title:
        asked["title"] = title
    return {
        "source": "jellyfin",
        # The brand, never translated: a member matches it against the software they run.
        "name": "Jellyfin",
        "url": f"{base}{OPEN_PATH}?{urlencode(asked)}",
    }


def open_at(viewer, kind, *, title="", ids=None, season=None, episode=None):
    """Return the viewer's own link to this title, or ``None`` for everybody else.

    Never the page owner's: that would publish their household server's address.
    """
    connection = browsable_for(viewer)
    if connection is None:
        return None
    return open_link(
        connection.browse_url, kind, title=title, ids=ids, season=season, episode=episode
    )
