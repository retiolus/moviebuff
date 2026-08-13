"""What an account has seen, and what it means to see, as one grid of posters.

A shelf is what somebody's page shows under Watched and under Watchlist: films
and series side by side, each one a poster. Both kinds are read into the same
card here rather than each page inventing its own shape for the same two rows,
because the grid is the same grid wherever the account lives — the reader's own
page, another member's, an account on another server.

A card carries what the shelf can be read by as well as what is drawn: the day
the thing was seen, the day it came out, the grade it was given, how long it
runs. Which of them the grid is ordered by is the reader's to choose, and the
address is where the choice is kept.
"""

from __future__ import annotations

from operator import itemgetter

from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from movies.models import Watchlist
from movies.selectors import watched_movies
from tv.selectors import (
    episode_totals,
    latest_watch_dates,
    member_ratings,
    watched_shows,
    watchlist_shows,
)

# The two shelves a page shows, spelled the way the address spells them.
WATCHED = "watched"
WATCHLIST = "watchlist"

# What a shelf can be read by. The first is the shelf's own order, and is named
# after the shelf rather than after itself: what "recent" means to a list of
# things seen is not what it means to a list of things meant to be seen.
RECENT = "recent"
TITLE = "title"
RELEASED = "released"
RATING = "rating"
LENGTH = "length"

ASCENDING = "asc"
DESCENDING = "desc"


def _by_name(card):
    """Order by title, the way a shelf of physical things would be."""
    return card["title"].casefold()


_READ = {
    RECENT: itemgetter("when"),
    TITLE: _by_name,
    RELEASED: itemgetter("released"),
    RATING: itemgetter("rating"),
    LENGTH: itemgetter("minutes"),
}

# Which way round each ordering reads before anybody says: a date, a grade and a
# length open on the largest, a name on its first letter.
_OPENS_ON_LARGEST = frozenset({RECENT, RELEASED, RATING, LENGTH})

_LABELS = {
    TITLE: _("Name"),
    RELEASED: _("Release date"),
    RATING: _("Rating"),
    LENGTH: _("Length"),
}
_SHELF_ORDER_LABELS = {
    WATCHED: _("Recently watched"),
    WATCHLIST: _("Recently added"),
}


def _offered(shelf):
    """Return the orderings a shelf can be read in, its own order first.

    A grade orders what has been seen. Nothing on a watchlist has been graded by
    the account whose list it is, so the ordering is left off it rather than
    offered and empty.
    """
    if shelf == WATCHLIST:
        return (RECENT, TITLE, RELEASED, LENGTH)
    return (RECENT, TITLE, RELEASED, RATING, LENGTH)


def sort_options(shelf):
    """Return what the reader may order a shelf by, in the order it is offered."""
    return [
        {
            "key": key,
            "label": _SHELF_ORDER_LABELS[shelf] if key == RECENT else _LABELS[key],
        }
        for key in _offered(shelf)
    ]


def arrangement(request, shelf):
    """Return how the address asks for a shelf to be read, defaults filled in.

    Everything unreadable falls back rather than failing: an ordering a shelf
    does not offer, a direction spelled some other way, a word nobody minted.
    An address is typed, shared and kept in a bookmark, and none of those are
    worth a page that will not open.
    """
    sort = request.GET.get("sort", "")
    if sort not in _offered(shelf):
        sort = RECENT
    order = request.GET.get("order", "")
    if order not in (ASCENDING, DESCENDING):
        order = DESCENDING if sort in _OPENS_ON_LARGEST else ASCENDING
    descending = order == DESCENDING
    return {
        "shelf": shelf,
        "sort": sort,
        "order": order,
        "descending": descending,
        "flipped": ASCENDING if descending else DESCENDING,
        "options": sort_options(shelf),
    }


def arrange(cards, how):
    """Return the cards read the way ``how`` asks, what cannot be read last.

    A film whose length nobody recorded is not the shortest one, and a show
    nobody graded is not the worst: neither belongs at either end. They sit
    after everything the shelf could order, whichever way round it was read.
    """
    read = _READ[how["sort"]]
    known = [card for card in cards if read(card) is not None]
    unknown = [card for card in cards if read(card) is None]
    for group in (known, unknown):
        group.sort(key=_by_name)
    # Two passes rather than one compound key: reversing a pair would reverse
    # the tie-break with it, and titles read A to Z either way round.
    known.sort(key=read, reverse=how["descending"])
    return known + unknown


def _movie_card(movie, when, *, rating=None):
    """Describe a film as a poster on the shared grid, marked at ``when``."""
    return {
        "kind": "movie",
        "key": f"movie-{movie.id}",
        "href": reverse("movie_details", args=[movie.id]),
        "poster_url": movie.poster_url_card,
        "title": movie.title,
        "year": movie.release_date.year if movie.release_date else "",
        "when": when,
        "released": movie.release_date,
        "rating": rating,
        "minutes": movie.runtime_minutes,
    }


def _show_card(show, when, *, rating=None, minutes=None):
    """Describe a series as a poster on the shared grid, marked at ``when``."""
    return {
        "kind": "tv",
        "key": f"tv-{show.id}",
        "href": show.get_absolute_url(),
        "poster_url": show.poster_url_card,
        "title": show.title,
        "year": show.first_air_date.year if show.first_air_date else "",
        "when": when,
        "released": show.first_air_date,
        "rating": rating,
        "minutes": minutes,
    }


def _show_length(show, episodes):
    """How long a whole series runs: one episode's length, as many times over."""
    if not show.episode_runtime or not episodes:
        return None
    return show.episode_runtime * episodes


def _newest_first(cards):
    cards.sort(key=itemgetter("when"), reverse=True)
    return cards


def watched_cards(user):
    """A member's watched films and shows as one grid, most recently watched first.

    Ordered by the day each thing was seen, never by the day it was entered: a
    film logged today as seen in 2023 belongs among the things of 2023, and a
    show marked watched in 2023 belongs back at the top the moment a new episode
    of it is logged.
    """
    cards = [
        _movie_card(entry.movie, entry.watched_date, rating=entry.rating)
        for entry in watched_movies(user)
    ]
    shelves = list(watched_shows(user))
    show_ids = [shelf.show_id for shelf in shelves]
    seen = latest_watch_dates(user, show_ids)
    grades = member_ratings(user, show_ids)
    episodes = episode_totals(show_ids)
    cards += [
        # A show nobody logged a viewing of is dated by the only thing that
        # happened to it: the day it was put on the shelf.
        _show_card(
            shelf.show,
            seen.get(shelf.show_id) or shelf.updated_at,
            rating=grades.get(shelf.show_id),
            minutes=_show_length(shelf.show, episodes.get(shelf.show_id)),
        )
        for shelf in shelves
    ]
    return _newest_first(cards)


def watchlist_cards(user):
    """A member's wished-for films and shows as one grid, most recently added first."""
    rows = (
        Watchlist.objects.filter(user=user).select_related("movie").order_by("-added_date")
    )
    cards = [_movie_card(row.movie, row.added_date) for row in rows]
    shelves = list(watchlist_shows(user))
    episodes = episode_totals([shelf.show_id for shelf in shelves])
    cards += [
        _show_card(
            shelf.show,
            shelf.updated_at,
            minutes=_show_length(shelf.show, episodes.get(shelf.show_id)),
        )
        for shelf in shelves
    ]
    return _newest_first(cards)
