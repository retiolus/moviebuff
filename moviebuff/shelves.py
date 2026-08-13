"""What an account has seen, and what it means to see, as one grid of posters.

A shelf is what somebody's page shows under Watched and under Watchlist: films
and series side by side, each one a poster. Both kinds are read into the same
card here rather than each page inventing its own shape for the same two rows,
because the grid is the same grid wherever the account lives — the reader's own
page, another member's, an account on another server.
"""

from __future__ import annotations

from django.urls import reverse

from movies.models import Watchlist
from movies.selectors import watched_movies
from tv.selectors import latest_watch_dates, watched_shows, watchlist_shows

# The two shelves a page shows, spelled the way the address spells them.
WATCHED = "watched"
WATCHLIST = "watchlist"


def _movie_card(movie, when):
    """Describe a film as a poster on the shared grid, marked at ``when``."""
    return {
        "kind": "movie",
        "key": f"movie-{movie.id}",
        "href": reverse("movie_details", args=[movie.id]),
        "poster_url": movie.poster_url_card,
        "title": movie.title,
        "year": movie.release_date.year if movie.release_date else "",
        "when": when,
    }


def _show_card(show, when):
    """Describe a series as a poster on the shared grid, marked at ``when``."""
    return {
        "kind": "tv",
        "key": f"tv-{show.id}",
        "href": show.get_absolute_url(),
        "poster_url": show.poster_url_card,
        "title": show.title,
        "year": show.first_air_date.year if show.first_air_date else "",
        "when": when,
    }


def watched_cards(user):
    """A member's watched films and shows as one grid, most recently watched first.

    Ordered by the day each thing was seen, never by the day it was entered: a
    film logged today as seen in 2023 belongs among the things of 2023, and a
    show marked watched in 2023 belongs back at the top the moment a new episode
    of it is logged.
    """
    cards = [_movie_card(entry.movie, entry.watched_date) for entry in watched_movies(user)]
    shelves = list(watched_shows(user))
    seen = latest_watch_dates(user, [shelf.show_id for shelf in shelves])
    cards += [
        # A show nobody logged a viewing of is dated by the only thing that
        # happened to it: the day it was put on the shelf.
        _show_card(shelf.show, seen.get(shelf.show_id) or shelf.updated_at)
        for shelf in shelves
    ]
    cards.sort(key=lambda card: card["when"], reverse=True)
    return cards


def watchlist_cards(user):
    """A member's wished-for films and shows as one grid, most recently added first."""
    rows = (
        Watchlist.objects.filter(user=user).select_related("movie").order_by("-added_date")
    )
    cards = [_movie_card(row.movie, row.added_date) for row in rows]
    cards += [_show_card(shelf.show, shelf.updated_at) for shelf in watchlist_shows(user)]
    cards.sort(key=lambda card: card["when"], reverse=True)
    return cards
