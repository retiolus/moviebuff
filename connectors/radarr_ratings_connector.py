"""IMDb, Metacritic and Trakt scores for a movie from the Radarr metadata feed, keyed by IMDb id
(films only).
"""

from __future__ import annotations

from ._http import request_json

_URL = "https://api.radarr.video/v1/movie/imdb/{imdb_id}"

# Rotten Tomatoes is read richer from its own index and TMDB is already on the row.
_SOURCES = {
    "Imdb": "imdb",
    "Metacritic": "metacritic",
    "Trakt": "trakt",
}


class RadarrRatingsConnector:
    """Fetch a movie's IMDb, Metacritic and Trakt scores from the Radarr feed."""

    def get_movie_ratings(self, imdb_id):
        if not imdb_id:
            return None
        data = request_json("GET", _URL.format(imdb_id=imdb_id))
        if not isinstance(data, list) or not data:
            return None
        ratings = data[0].get("MovieRatings")
        if not isinstance(ratings, dict):
            return None
        out = {}
        for source, key in _SOURCES.items():
            entry = ratings.get(source)
            if isinstance(entry, dict) and entry.get("Value"):
                out[key] = {"value": entry["Value"], "count": entry.get("Count") or 0}
        return out or None
