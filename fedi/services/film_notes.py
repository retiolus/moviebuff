"""What a film entry says on the wire: a viewing, and a film put on the watchlist.

Only the film's own part of the note. Its address, audience, verb and delivery are
:mod:`fedi.services.entry_notes`'s, the same for a series.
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

    A ``rewatch`` says so in its sentence, so a reader can tell it from a first
    viewing; its fields are a viewing's like any other.
    """
    movie = watched.movie
    body = {
        "content": build_activity_content(watched, verb="Rewatched" if rewatch else "Watched"),
        **_identifiers(movie),
        # The identifiers above only resolve for a peer reading the same
        # catalogues; this points at the movie itself, which anyone can fetch.
        # The words the sentence ends on are declared beside it, or a server that
        # files posts by word has nothing to file this one under.
        "tag": [
            movie_tag(movie),
            *hashtag_tags(hashtags_for("Movie", watched=True, rating=watched.rating)),
        ],
        # What the note is a record of, said outright. The sentence in ``content``
        # says it too, but only in English and only to a reader, and a peer should
        # not have to parse prose to know it is looking at a viewing.
        ACTION_FIELD: WATCHED,
    }
    if watched.watched_date:
        # ActivityStreams 2.0 §4.5: when the viewing being described happened.
        #
        # Localised first, because the offset it is written with is what tells a
        # reader which day this was. The same instant reads as two different days
        # depending on where it came from: a viewing just logged still carries the
        # member's own zone, while the same row read back from the database wears
        # UTC — so a viewing logged at half past midnight was published as that
        # day and silently republished as the one before it the moment an import
        # came along and filled in its grade.
        body["startTime"] = timezone.localtime(watched.watched_date).isoformat()
    if watched.rating is not None:
        body["rating"] = watched.rating
    if watched.review:
        body["review"] = watched.review
        if watched.spoiler:
            # The content warning every Mastodon-like server folds a post under,
            # naming the film it spoils as the sentence does, by title and year,
            # so a reader who has seen it can open it.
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
    """What putting a film on the watchlist says."""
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
