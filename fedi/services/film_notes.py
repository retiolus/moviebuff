"""What a film entry says on the wire: a viewing, and a film put on the watchlist.

Only the film's own part; the rest is :mod:`fedi.services.entry_notes`.
"""

from __future__ import annotations

from django.utils import timezone
from django.utils.html import escape

from activities.utils import build_activity_content, hashtags_for
from fedi.services.entry_notes import poster_attachment
from fedi.services.movies import ACTION_FIELD, WATCHED, WATCHLIST, movie_tag, release_date_of
from fedi.services.notes import hashtag_tags
from fedi.utils import absolute_url


def _identifiers(movie) -> dict:
    """The catalogue ids a peer reading the same catalogues resolves the film by."""
    ids = {}
    if movie.tmdb_id is not None:
        ids["tmdb_id"] = movie.tmdb_id
    if movie.imdb_id:
        ids["imdb_id"] = movie.imdb_id
    # ActivityStreams 2.0 § 3.3 allows custom extension properties
    return {"movie": ids} if ids else {}


def viewing_body(watched, *, rewatch: bool = False) -> dict:
    """What a viewing of a film says: the sentence, the film, the day, the grade and words.

    A ``rewatch`` says so in its sentence.
    """
    movie = watched.movie
    body = {
        "content": build_activity_content(watched, verb="Rewatched" if rewatch else "Watched"),
        **_identifiers(movie),
        # Identifiers only resolve for a peer reading the same catalogues, so the movie is linked.
        # The sentence's tags are declared too, or a server filing by word has nothing for it.
        "tag": [
            movie_tag(movie),
            *hashtag_tags(hashtags_for("Movie", watched=True, rating=watched.rating)),
        ],
        # What the note records, said outright: a peer should not parse prose to know it.
        ACTION_FIELD: WATCHED,
    }
    if watched.watched_date:
        # ActivityStreams 2.0 §4.5. Localised first: a just-logged viewing wears the member's
        # zone, the row read back wears UTC, so half past midnight republished as the day before.
        body["startTime"] = timezone.localtime(watched.watched_date).isoformat()
    if watched.rating is not None:
        body["rating"] = watched.rating
    if watched.review:
        body["review"] = watched.review
        if watched.spoiler:
            # The content warning Mastodon-like servers fold a post under, naming the film as
            # the sentence does.
            released = release_date_of(movie)
            year = released.year if released else None
            body["summary"] = (
                f"Spoiler: {movie.title} ({year})" if year else f"Spoiler: {movie.title}"
            )
            body["sensitive"] = True
    if movie.poster_url_card:
        body["attachment"] = poster_attachment(movie.poster_url_card, f"Poster: {movie.title}")
    return body


def watchlist_body(movie) -> dict:
    url = absolute_url(f"/movies/details/{movie.id}/")
    body = {
        "content": f'Added <a href="{url}">{escape(movie.title)}</a> to watchlist',
        **_identifiers(movie),
        "tag": [movie_tag(movie)],
        ACTION_FIELD: WATCHLIST,
    }
    if movie.poster_url_card:
        body["attachment"] = poster_attachment(movie.poster_url_card, f"Poster: {movie.title}")
    return body
