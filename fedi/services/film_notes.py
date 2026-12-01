"""What a film entry says on the wire: a viewing, and a film put on the watchlist.

Only the film's own part; the rest is :mod:`fedi.services.entry_notes`.
"""

from __future__ import annotations

from django.utils import timezone, translation
from django.utils.html import escape
from django.utils.translation import pgettext

from activities.utils import build_activity_content, hashtags_for, spoiler_warning
from fedi.services.entry_notes import poster_attachment
from fedi.services.languages import labelled
from fedi.services.markup import hashtag_tags, with_words, written
from fedi.services.movies import (
    ACTION_FIELD,
    WATCHED,
    WATCHLIST,
    movie_tag,
    release_date_of,
    start_time_precision,
)
from fedi.utils import absolute_url
from moviebuff.languages import sentence_language
from moviebuff.time_zones import zone_named


def _identifiers(movie) -> dict:
    """The catalogue ids a peer reading the same catalogues resolves the film by."""
    ids = {}
    if movie.tmdb_id is not None:
        ids["tmdb_id"] = movie.tmdb_id
    if movie.imdb_id:
        ids["imdb_id"] = movie.imdb_id
    # ActivityStreams 2.0 § 3.3 allows custom extension properties
    return {"movie": ids} if ids else {}


def _spoiled(movie) -> str:
    """Name the film a review spoils as the sentence does, by title and year."""
    released = release_date_of(movie)
    return f"{movie.title} ({released.year})" if released else movie.title


def viewing_body(watched, *, rewatch: bool = False, mentions: bool = False) -> dict:
    """What a viewing of a film says: the sentence, the film, the day, the grade and words.

    A ``rewatch`` says so in its sentence; ``mentions`` links the accounts its words name.
    """
    movie = watched.movie
    words = written(
        watched.review, mentions=mentions, author=getattr(watched.user, "fediactor", None)
    )
    # Only the member's words carry a language: without them the sentence stays English.
    language = watched.language if watched.review else ""
    with translation.override(sentence_language(language)):
        if rewatch:
            verb = pgettext("note sentence", "Rewatched")
        else:
            verb = pgettext("note sentence", "Watched")
        content = build_activity_content(watched, verb=verb, review_html=words.html)
        warning = spoiler_warning(_spoiled(movie)) if watched.review and watched.spoiler else ""
    body = {
        "content": content,
        **labelled(content, language),
        **_identifiers(movie),
        # Identifiers only resolve for a peer reading the same catalogues, so the movie is linked.
        # The sentence's tags are declared too, or a server filing by word has nothing for it.
        "tag": [
            movie_tag(movie),
            *with_words(
                hashtag_tags(hashtags_for("Movie", watched=True, rating=watched.rating)), words
            ),
        ],
        # What the note records, said outright: a peer should not parse prose to know it.
        ACTION_FIELD: WATCHED,
    }
    if watched.watched_date:
        # ActivityStreams 2.0 §4.5, in the zone it was dated in: the offset says which day it was.
        zone = zone_named(watched.watched_zone) or timezone.get_default_timezone()
        body["startTime"] = timezone.localtime(watched.watched_date, zone).isoformat()
        body.update(start_time_precision(watched.watched_precision))
    if watched.rating is not None:
        body["rating"] = watched.rating
    if watched.review:
        body["review"] = watched.review
        if warning:
            body["summary"] = warning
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
