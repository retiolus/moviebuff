from __future__ import annotations

"""Utilities for handling remote ActivityPub movie activities.

ActivityStreams 2.0 Core §3.3 allows objects to be extended with
application-specific properties.  ``parse_remote_movie_activity`` validates
and extracts the MovieBuff extension.
"""

from typing import Any, Dict, Optional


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
