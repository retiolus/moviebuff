"""Tie a film a peer talks about to the film this server holds.

Two instances name the same film differently — each numbers its own catalogue —
so the only thing they can agree on is an identifier neither of them owns. The
`movie` extension carries those (ActivityStreams 2.0 Core §3.3), and this
resolves them to a local :class:`~movies.models.Movie`.
"""

from __future__ import annotations

from django.conf import settings
from connectors.tmdb_connector import TMDbConnector
from fedi.utils import ensure_movie
from movies.models import Movie

# What TMDB calls a field, and what this project calls it.
TMDB_FIELDS = {
    "title": "title",
    "overview": "overview",
    "release_date": "release_date",
    "original_language": "original_language",
    "budget": "budget",
    "runtime": "runtime",
    "vote_average": "tmdb_vote_average",
    "vote_count": "tmdb_vote_count",
    "imdb_id": "imdb_id",
    "poster_path": "tmdb_poster_path",
}


def ensure_movie_from_note(obj: dict) -> Movie | None:
    """Return the local film a note is about, creating it when it is unknown.

    ActivityStreams 2.0 Core §3.3 allows objects to be extended with
    non-standard properties such as ``movie``. MovieBuff uses ``tmdb_id`` and
    ``imdb_id`` from this extension to populate its database.
    """
    movie_obj = obj.get("movie")
    if not isinstance(movie_obj, dict):
        return None
    tmdb_id = movie_obj.get("tmdb_id")
    imdb_id = movie_obj.get("imdb_id")
    if tmdb_id is None and not imdb_id:
        return None
    # Leave the release date unset rather than inventing one: a placeholder here
    # is indistinguishable from real data, and the enrichment below only fills
    # fields that are still empty.
    movie = ensure_movie(
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        title="",
        overview="",
        tmdb_poster_path="",
    )
    # Without a TMDb identifier we cannot enrich metadata, but we still return
    # the ensured ``Movie`` instance.
    if not movie.tmdb_id:
        return movie
    if movie.title and movie.overview and movie.release_date and movie.tmdb_poster_path:
        return movie
    try:
        connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        data = connector.get_movie_details(movie.tmdb_id)
    except Exception:
        return movie
    fields = []
    for src, dest in TMDB_FIELDS.items():
        value = data.get(src)
        if value and not getattr(movie, dest):
            setattr(movie, dest, value)
            fields.append(dest)
    if fields:
        movie.save(update_fields=fields)
        # TMDB values arrive as strings and floats; reload so callers get them
        # with the types the model declares.
        movie.refresh_from_db()
    return movie
