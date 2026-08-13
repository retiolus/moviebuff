"""Rotten Tomatoes critic and audience scores, without an account.

Rotten Tomatoes powers its own site search from a public Algolia index; the
application id and search-only key below are the ones its website ships to every
visitor, not a credential of ours — there is nothing here to keep secret or to
rotate. We query that same index, then pick the row whose title and year match
what we are looking at, the way a person scanning the results would.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from urllib.parse import urlencode

from ._http import request_json

# Rotten Tomatoes' own public site-search index. Public by design (it answers the
# search box on rottentomatoes.com); see the module docstring.
_APP_ID = "79FRDP12PN"
_API_KEY = "175588f6e5f8319b27702e4cc4013561"
_URL = f"https://{_APP_ID.lower()}-dsn.algolia.net/1/indexes/*/queries"
_INDEX = "content_rt"
_AGENT = "Algolia for JavaScript (4.14.3); Browser (lite)"
_SITE = "https://www.rottentomatoes.com"

# Below this a title is a different work that happened to rank; a wrong score is
# worse than none, so a weak match is dropped rather than shown.
_MIN_SCORE = 0.4
_THE = re.compile(r"\bthe\b ?", re.IGNORECASE)
_NOISE = re.compile(r"[^a-z0-9]+")


class RottenTomatoesConnector:
    """Fetch a movie's or show's critic and audience scores from Rotten Tomatoes."""

    def get_movie_ratings(self, title, year=None):
        return self._lookup(title, year, kind="movie")

    def get_tv_ratings(self, title, year=None):
        return self._lookup(title, year, kind="tv")

    def _lookup(self, title, year, *, kind):
        if not title:
            return None
        # RT indexes some films without a leading article; dropping it widens the
        # net for movies, while shows are searched as titled.
        query = _THE.sub("", title) if kind == "movie" else title
        hits = self._search(query, kind)
        best = self._best_match(hits, title, year)
        if best is None:
            return None
        scores = best.get("rottenTomatoes") or {}
        critics = scores.get("criticsScore")
        audience = scores.get("audienceScore")
        if critics is None and audience is None:
            return None
        vanity = best.get("vanity")
        path = "m" if kind == "movie" else "tv"
        return {
            "critics_score": critics,
            "audience_score": audience,
            "url": f"{_SITE}/{path}/{vanity}" if vanity else None,
        }

    def _search(self, query, kind):
        params = urlencode({"filters": f'isEmsSearchable=1 AND type:"{kind}"', "hitsPerPage": 20})
        payload = {"requests": [{"indexName": _INDEX, "query": query, "params": params}]}
        data = request_json(
            "POST",
            _URL,
            headers={
                "Content-Type": "application/json",
                "x-algolia-agent": _AGENT,
                "x-algolia-api-key": _API_KEY,
                "x-algolia-application-id": _APP_ID,
            },
            json=payload,
        )
        if not isinstance(data, dict):
            return []
        results = data.get("results") or []
        return results[0].get("hits", []) if results else []

    def _best_match(self, hits, title, year):
        """Return the hit that best fits the title and year, or ``None``."""
        wanted = _normalise(title)
        best, best_score = None, 0.0
        for hit in hits:
            names = [hit.get("title", ""), *(hit.get("titles") or []), *(hit.get("aka") or [])]
            similarity = max((_similarity(wanted, _normalise(n)) for n in names), default=0.0)
            # A hit that carries scores is preferred over a bare metadata twin that
            # ranks as well on name and year, so the strip is not lost to a stub.
            scored = 1.0 if _has_scores(hit) else 0.5
            score = similarity * _year_factor(year, hit.get("releaseYear")) * scored
            if score > best_score:
                best, best_score = hit, score
        return best if best_score >= _MIN_SCORE else None


def _has_scores(hit):
    rt = hit.get("rottenTomatoes") or {}
    return rt.get("criticsScore") is not None or rt.get("audienceScore") is not None


def _normalise(text):
    return _NOISE.sub(" ", (text or "").lower()).strip()


def _similarity(a, b):
    if not a or not b:
        return 0.0
    return 1.0 if a == b else SequenceMatcher(None, a, b).ratio()


def _year_factor(wanted, found):
    """Weight a match by year closeness; an unknown or unreadable year is neutral."""
    try:
        gap = abs(int(wanted) - int(found))
    except (TypeError, ValueError):
        return 0.85
    return max(0.0, 1.0 - 0.3 * gap)
