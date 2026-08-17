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

from movies.models import Watched, Watchlist
from movies.selectors import watched_movies
from tv.models import TvShelf
from tv.selectors import (
    episode_totals,
    member_ratings,
    watched_shows,
    watchlist_shows,
)

# The two shelves a page shows, spelled the way the address spells them.
WATCHED = "watched"
WATCHLIST = "watchlist"


def offer_logging(cards, user) -> None:
    """Say which activity cards may offer the reader a log of their own.

    Reading that somebody watched something is the moment you know whether you
    have; the shortest way from there used to be the title's page and back.

    Only for a title this server holds — a card pointing at a peer's copy has
    nothing here to log — and only where the reader has nothing on it yet. An
    offer to mark a film watched, under a film they watched last year, is a
    button that lies about what it would do.
    """
    if user is None or not user.is_authenticated:
        for card in cards:
            card["can_log"] = False
        return
    wanted: dict[str, set] = {}
    for card in cards:
        if card.get("subject_id") and card.get("kind"):
            wanted.setdefault(card["kind"], set()).add(card["subject_id"])
    held = _already_shelved(user, wanted)
    for card in cards:
        named = (card.get("kind"), card.get("subject_id"))
        card["can_log"] = bool(card.get("subject_id")) and named not in held


def _already_shelved(user, wanted: dict) -> set:
    """Return which of the titles named are on one of the reader's own shelves.

    One query per kind for the whole page, because a feed draws twenty cards
    and asking per card is what turns a page into a hundred round trips.
    """
    held = set()
    films = wanted.get("movie")
    if films:
        for model in (Watched, Watchlist):
            held |= {
                ("movie", movie_id)
                for movie_id in model.objects.filter(
                    user=user, movie_id__in=films
                ).values_list("movie_id", flat=True)
            }
    for level in ("show", "season", "episode"):
        ids = wanted.get(level)
        if not ids:
            continue
        field = f"{level}_id"
        held |= {
            (level, subject_id)
            for subject_id in TvShelf.objects.filter(
                user=user, **{f"{field}__in": ids}
            ).values_list(field, flat=True)
        }
    return held

# How many posters a screenful of shelf is, wherever the shelf is drawn.
POSTERS_PER_PAGE = 12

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

# The two ways a shelf is shown: the titles on it, or the marks it was built
# from. The first is what a shelf is; the second is what was said along the way,
# and is why the marks are still reachable from where they landed.
POSTERS = "posters"
ACTIVITY = "activity"


def shelf_view(request, shelf):
    """Return which shelf is being read and which of its two views is asked for."""
    asked = request.GET.get("view", "")
    return {"shelf": shelf, "view": ACTIVITY if asked == ACTIVITY else POSTERS}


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
        **shelf_view(request, shelf),
        "sort": sort,
        "order": order,
        "descending": descending,
        "flipped": ASCENDING if descending else DESCENDING,
        "options": sort_options(shelf),
        "decade": _asked_decade(request),
        "genre": request.GET.get("genre", "").strip(),
    }


def _asked_decade(request):
    """The decade the address asks to be left with, if it asks for one at all."""
    try:
        return int(request.GET.get("decade", ""))
    except ValueError:
        return None


def _decade_of(released):
    """The ten years a thing came out in, named by the first of them."""
    return released.year // 10 * 10 if released else None


def _facets(cards):
    """Return the decades and the genres a shelf actually holds.

    Drawn from the shelf rather than from a list of every decade there has been
    or every genre TMDB names: a choice that would leave the grid empty is one
    nobody should be offered.
    """
    return {
        "decades": sorted(
            {card["decade"] for card in cards if card["decade"] is not None}, reverse=True
        ),
        "genres": sorted({genre for card in cards for genre in card["genres"]}),
    }


def _narrow(cards, how):
    """Keep the cards the reader asked to be left with."""
    decade, genre = how["decade"], how["genre"]
    if decade is None and not genre:
        return cards
    return [
        card
        for card in cards
        if (decade is None or card["decade"] == decade)
        and (not genre or genre in card["genres"])
    ]


def read_shelf(request, shelf, cards):
    """Return a shelf as the address asks for it, and how it came to ask.

    The one call a page makes: what to draw, and everything the controls above
    it need to say what was asked for and what else could be. What is counted as
    held is the whole shelf, never the part left after narrowing — that number
    belongs to the tab above, which names the shelf and not this reading of it.
    """
    how = arrangement(request, shelf)
    how["holds"] = len(cards)
    how.update(_facets(cards))
    # Being asked to narrow to something the shelf does not hold is answered
    # with the shelf. An address is typed, kept in a bookmark and followed long
    # after the shelf it was written for has changed under it.
    if how["decade"] not in how["decades"]:
        how["decade"] = None
    if how["genre"] not in how["genres"]:
        how["genre"] = ""
    how["narrowed"] = bool(how["decade"] or how["genre"])
    return arrange(_narrow(cards, how), how), how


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


def movie_card(movie, when, *, rating=None):
    """Describe a film as a poster on the shared grid, marked at ``when``.

    Public because a peer's shelf is drawn from the same card: what a card holds
    is decided here, once, whether the row behind it came from this server's
    tables or from a note somebody else's server published.
    """
    return {
        "kind": "movie",
        "key": f"movie-{movie.id}",
        "href": reverse("movie_details", args=[movie.id]),
        "poster_url": movie.poster_url_card,
        "title": movie.title,
        "year": movie.release_date.year if movie.release_date else "",
        "when": when,
        "released": movie.release_date,
        "decade": _decade_of(movie.release_date),
        "genres": movie.genres or [],
        "rating": rating,
        "minutes": movie.runtime_minutes,
    }


def show_card(show, when, *, rating=None, minutes=None):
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
        "decade": _decade_of(show.first_air_date),
        "genres": show.genres or [],
        "rating": rating,
        "minutes": minutes,
    }


def show_length(show, episodes):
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
        movie_card(entry.movie, entry.watched_date, rating=entry.rating)
        for entry in watched_movies(user)
    ]
    marks = watched_shows(user)
    show_ids = [show.id for show, _when in marks]
    grades = member_ratings(user, show_ids)
    episodes = episode_totals(show_ids)
    cards += [
        show_card(
            show,
            when,
            rating=grades.get(show.id),
            minutes=show_length(show, episodes.get(show.id)),
        )
        for show, when in marks
    ]
    return _newest_first(cards)


def watchlist_cards(user):
    """A member's wished-for films and shows as one grid, most recently added first."""
    rows = (
        Watchlist.objects.filter(user=user).select_related("movie").order_by("-added_date")
    )
    cards = [movie_card(row.movie, row.added_date) for row in rows]
    marks = watchlist_shows(user)
    episodes = episode_totals([show.id for show, _when in marks])
    cards += [
        show_card(show, when, minutes=show_length(show, episodes.get(show.id)))
        for show, when in marks
    ]
    return _newest_first(cards)
