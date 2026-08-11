"""Tie a film a peer talks about to the film this server holds.

Two instances name the same film differently — each numbers its own catalogue —
so the only thing they can agree on is an identifier neither of them owns. The
`movie` extension carries those (ActivityStreams 2.0 Core §3.3), and everything
here resolves them to a local :class:`~movies.models.Movie` before a viewing
read from a peer is filed against it.
"""

from __future__ import annotations

from django.conf import settings
from django.utils.dateparse import parse_date, parse_datetime

from connectors.tmdb_connector import TMDbConnector
from fedi.models import FediRemoteActor, FediRemoteReview
from fedi.utils import ensure_movie
from movies.models import Movie

# A peer decides how long its own reviews are; this bounds what we keep of one.
MAX_REVIEW_CHARS = 2000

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


def _rating_of(obj: dict) -> float | None:
    """Return the rating a note carries, out of five, or nothing."""
    rating = obj.get("rating")
    if rating is None or isinstance(rating, bool):
        return None
    try:
        rating = float(rating)
    except (TypeError, ValueError):
        return None
    # A peer is free to send anything; a grade outside the scale is not a grade.
    return rating if 0.0 <= rating <= 5.0 else None


def _watched_date_of(obj: dict):
    """Return the day a note says the film was watched on.

    ActivityStreams 2.0 §4.5 types ``startTime`` as a dateTime, but a viewing is
    logged as a day, so both spellings are accepted.
    """
    raw = obj.get("startTime")
    if not isinstance(raw, str) or not raw:
        return None
    moment = parse_datetime(raw)
    if moment is not None:
        return moment.date()
    return parse_date(raw)


def upsert_remote_review(
    remote_actor: FediRemoteActor, obj: dict
) -> FediRemoteReview | None:
    """File a peer's viewing under the local film, or drop it if it is no longer one.

    An edit reaches us as an ``Update`` naming the same object, so the row is
    replaced. An edit that removes both the grade and the text leaves nothing
    worth showing, and the row goes with it.
    """
    ap_id = obj.get("id")
    if not isinstance(ap_id, str) or not ap_id:
        return None

    movie = ensure_movie_from_note(obj)
    rating = _rating_of(obj)
    review = obj.get("review")
    # Kept as the plain text it is sent as, and escaped where it is rendered.
    # Sanitizing it here would store entities that a second escaping shows raw.
    review = review.strip()[:MAX_REVIEW_CHARS] if isinstance(review, str) else ""

    if movie is None or (rating is None and not review):
        FediRemoteReview.objects.filter(ap_id=ap_id).delete()
        return None

    url = obj.get("url")
    published = obj.get("published")
    remote_review, _ = FediRemoteReview.objects.update_or_create(
        ap_id=ap_id,
        defaults={
            "remote_actor": remote_actor,
            "movie": movie,
            "rating": rating,
            "review": review,
            "watched_date": _watched_date_of(obj),
            "published": parse_datetime(published) if isinstance(published, str) else None,
            "url": url if isinstance(url, str) else "",
        },
    )
    return remote_review


def forget_remote_review(object_id: str) -> int:
    """Drop the viewing a peer deleted (ActivityPub §6.4)."""
    if not object_id:
        return 0
    removed, _ = FediRemoteReview.objects.filter(ap_id=object_id).delete()
    return removed
