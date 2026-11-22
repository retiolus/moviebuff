"""What an account has seen, and what it means to see, as one grid of posters.

A shelf is what somebody's page shows under Watched and under Watchlist: films
and series side by side, each one a poster. Both kinds are read into the same
card here rather than each page inventing its own shape for the same two rows,
because the grid is the same grid wherever the account lives — the reader's own
page, another member's, an account on another server.

A card carries what the shelf can be read by as well as what is drawn: the day
the thing was seen, the day it came out, how long it runs, and two grades that
are not the same grade — the one the account gave, and the one the catalogue
holds. Which of them the grid is ordered by is the reader's to choose, and the
address is where the choice is kept.
"""

from __future__ import annotations

import math
from operator import itemgetter

from django.db.models.functions import ExtractYear
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from moviebuff.catalogue_language import genre_name
from moviebuff.viewing_dates import OLDEST_FIRST, recency
from moviebuff.visibility import narrowed
from movies.models import Watched, Watchlist
from movies.selectors import watched_movies
from tv.models import TvWatch
from tv.selectors import (
    episode_totals,
    member_ratings,
    watched_shows,
    watching_shows,
    watchlist_shows,
)

# The shelves a page shows, spelled the way the address spells them. "Watching"
# is a shelf of its own because a series is only *watched* once every announced
# episode has been seen: folding the two together would put almost every series
# still coming out among the finished ones. Films never reach it — a film is seen
# or it is not.
WATCHED = "watched"
WATCHING = "watching"
WATCHLIST = "watchlist"
# A list somebody made, read with the same controls as a shelf. Not a tab of a
# profile, so nothing about it is kept in a ``tab`` of the address.
LIST = "list"
# A peer's list, read here off the post that carries it. It says nothing of when
# a title was put on it, so it cannot be read by that.
REMOTE_LIST = "remote_list"
# Everything somebody worked on, read off TMDB: nobody here put it together, and
# TMDB gives no running time in it.
FILMOGRAPHY = "filmography"
PROFILE_SHELVES = (WATCHED, WATCHING, WATCHLIST)

# The steps a grade is read in, highest first: half a star apart, as a grade is
# given. A series graded season by season has the mean of its seasons, which
# falls between two steps and is read as the nearer one.
GRADE_STEPS = tuple(step / 2 for step in range(10, 0, -1))

# How many posters a screenful of shelf is, wherever the shelf is drawn.
POSTERS_PER_PAGE = 12
# Rows, not posters: a row is a line tall, and a list read in order is read
# best without being cut every dozen entries — whichever server the list is on.
LIST_ROWS_PER_PAGE = 100

# What a shelf can be read by. The first is the shelf's own order, and is named
# after the shelf rather than after itself: what "recent" means to a list of
# things seen is not what it means to a list of things meant to be seen.
RECENT = "recent"
TITLE = "title"
RELEASED = "released"
RATING = "rating"
# The catalogue's own average, which every title has whether or not the account
# whose shelf this is has said anything about it. That is the whole point of it
# on a watchlist: nothing there has been graded by the person who put it there,
# and "what is the best thing I have not seen yet" is the question a watchlist
# is for.
TMDB_RATING = "tmdb"
LENGTH = "length"
# Two readings a list has and a shelf does not: the order its editors chose, and
# when the reader last saw each title — a list is somebody else's choice of
# things, and "which of these have I seen lately" is a question about the reader.
POSITION = "position"
SEEN = "seen"
# How many people have graded a title on TMDB: what a filmography opens on,
# because the films somebody is known for are the ones a reader is looking for
# there, and they are rarely the newest.
KNOWN = "known"

ASCENDING = "asc"
DESCENDING = "desc"

# The two ways a shelf is shown: the titles on it, or the entries it was built
# from. The first is what a shelf is; the second is what was said along the way,
# and is why the entries are still reachable from where they landed.
POSTERS = "posters"
ACTIVITY = "activity"

# The two kinds of thing a shelf holds, as a card names its kind — and as the
# address names the one the reader kept.
MOVIE = "movie"
SERIES = "tv"
KINDS = (MOVIE, SERIES)


def shelf_view(request, shelf):
    """Return which shelf is being read and which of its two views is asked for.

    The tab goes with it whichever view is read, because it is what the switch
    between the two links back to — the activity view needs it to offer the
    way back to the posters as much as the posters need it to offer the way on.
    """
    asked = request.GET.get("view", "")
    # Only a profile shelf was built from entries; a list has no activity to show.
    activity = asked == ACTIVITY and shelf in PROFILE_SHELVES
    return {
        "shelf": shelf,
        "view": ACTIVITY if activity else POSTERS,
        "tab": shelf if shelf in PROFILE_SHELVES else "",
    }


def asked_kind(request):
    """The one kind of thing the address asks to be left with, or none."""
    kind = request.GET.get("kind", "")
    return kind if kind in KINDS else ""


def _by_name(card):
    """Order by title, the way a shelf of physical things would be."""
    return card["title"].casefold()


_READ = {
    RECENT: itemgetter("when"),
    TITLE: _by_name,
    RELEASED: itemgetter("released"),
    RATING: itemgetter("rating"),
    TMDB_RATING: itemgetter("tmdb_rating"),
    LENGTH: itemgetter("minutes"),
    POSITION: itemgetter("rank"),
    SEEN: itemgetter("seen"),
    KNOWN: itemgetter("votes"),
}

# Which way round each ordering reads before anybody says: a date, a grade and a
# length open on the largest, a name on its first letter.
_OPENS_ON_LARGEST = frozenset({RECENT, RELEASED, RATING, TMDB_RATING, LENGTH, SEEN, KNOWN})

_LABELS = {
    TITLE: _("Name"),
    RELEASED: _("Release date"),
    # Not "your rating": the same grid draws somebody else's page and an account
    # on another server, where the grade on a card is theirs. What tells the two
    # apart is that the other one names its source.
    RATING: _("Rating"),
    TMDB_RATING: _("TMDB rating"),
    LENGTH: _("Length"),
    POSITION: _("List order"),
    SEEN: _("Recently watched by you"),
    KNOWN: _("Best known"),
}
_SHELF_ORDER_LABELS = {
    WATCHING: _("Recently watched"),
    WATCHED: _("Recently watched"),
    WATCHLIST: _("Recently added"),
    LIST: _("Recently added"),
}
# On a list the grade is the reader's own: the list is not anybody's record of
# what they saw, so the only grade it could be ordered by is the one in front of
# it.
_LIST_LABELS = {RATING: _("Your rating")}


def _offered(shelf, *, signed_in=False):
    """Return the orderings a shelf can be read in, its own order first.

    Two grades order a shelf and they are not the same grade. The one the
    account gave orders only what it has seen — nothing on a watchlist has been
    graded by the person whose list it is, so that ordering is left off there
    rather than offered and empty. The catalogue's own average is on every
    title either way, and on a watchlist it is the ordering that answers the
    question the list exists for.

    A list opens on the order its editors chose. What the reader graded and
    when they last saw each title are offered to a reader who is somebody.
    """
    if shelf == WATCHLIST:
        return (RECENT, TITLE, RELEASED, TMDB_RATING, LENGTH)
    mine = (RATING, SEEN) if signed_in else ()
    if shelf == LIST:
        return (POSITION, RECENT, TITLE, RELEASED, *mine, TMDB_RATING, LENGTH)
    if shelf == REMOTE_LIST:
        return (POSITION, TITLE, RELEASED, *mine, TMDB_RATING, LENGTH)
    if shelf == FILMOGRAPHY:
        return (KNOWN, RELEASED, TITLE, *mine, TMDB_RATING)
    return (RECENT, TITLE, RELEASED, RATING, TMDB_RATING, LENGTH)


def _label(shelf, key):
    if key == RECENT:
        return _SHELF_ORDER_LABELS[shelf]
    if shelf in (LIST, REMOTE_LIST, FILMOGRAPHY) and key in _LIST_LABELS:
        return _LIST_LABELS[key]
    return _LABELS[key]


def sort_options(shelf, *, signed_in=False):
    """Return what the reader may order a shelf by, in the order it is offered."""
    return [
        {"key": key, "label": _label(shelf, key)} for key in _offered(shelf, signed_in=signed_in)
    ]


def arrangement(request, shelf):
    """Return how the address asks for a shelf to be read, defaults filled in.

    Everything unreadable falls back rather than failing: an ordering a shelf
    does not offer, a direction spelled some other way, a word nobody minted.
    An address is typed, shared and kept in a bookmark, and none of those are
    worth a page that will not open.
    """
    signed_in = request.user.is_authenticated
    offered = _offered(shelf, signed_in=signed_in)
    sort = request.GET.get("sort", "")
    if sort not in offered:
        sort = offered[0]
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
        "options": sort_options(shelf, signed_in=signed_in),
        "kind": asked_kind(request),
        "decade": _asked_number(request, "decade"),
        "year": _asked_number(request, "year"),
        "genre": request.GET.get("genre", "").strip(),
        "grade": _asked_grade(request),
    }


def _asked_number(request, key):
    """The decade or year the address asks to be left with, if it asks for one at all."""
    try:
        return int(request.GET.get(key, ""))
    except ValueError:
        return None


def _asked_grade(request):
    """The step of grade the address asks to be left with, if it names one."""
    try:
        grade = float(request.GET.get("grade", ""))
    except ValueError:
        return None
    return grade if grade in GRADE_STEPS else None


def grade_step(grade):
    """The step nearest a grade: 3.6 is a 3½, 3.9 a 4, and 3.75 halfway goes up."""
    return max(GRADE_STEPS[-1], math.floor(grade * 2 + 0.5) / 2)


def decade_of(released):
    """The ten years a thing came out in, named by the first of them."""
    return released.year // 10 * 10 if released else None


def _facets(cards):
    """Return the decades, genres and years seen a shelf actually holds.

    Drawn from the shelf rather than from a list of every decade there has been
    or every genre TMDB names: a choice that would leave the grid empty is one
    nobody should be offered.
    """
    return {
        "decades": sorted(
            {card["decade"] for card in cards if card["decade"] is not None}, reverse=True
        ),
        # In the order the reader reads them, not the order TMDB's words sort in.
        "genres": sorted(
            {genre for card in cards for genre in card["genres"]},
            key=lambda genre: genre_name(genre).casefold(),
        ),
        # Only a shelf of things seen knows the years they were seen in.
        "years": sorted({year for card in cards for year in card.get("years", ())}, reverse=True),
    }


def _of_kind(cards, kind):
    """Keep the films, or the series, or both when no kind was asked for."""
    return [card for card in cards if card["kind"] == kind] if kind else cards


def grade_in(card, year):
    """The grade a card stands for, the one given in ``year`` when a year is asked.

    A film keeps the grade of each year it was seen in, which is the grade that
    year's recap counts it by; a series has the one grade its page shows.
    """
    if year is not None and card["kind"] == MOVIE and "grades" in card:
        return card["grades"].get(year)
    return card["rating"]


def _narrow(cards, how):
    """Keep the cards of the kind, decade, genre, year and grade asked for."""
    cards = _of_kind(cards, how["kind"])
    decade, genre, year, grade = how["decade"], how["genre"], how.get("year"), how.get("grade")
    if decade is None and not genre and year is None and grade is None:
        return cards
    return [
        card
        for card in cards
        if (decade is None or card["decade"] == decade)
        and (not genre or genre in card["genres"])
        and (year is None or year in card.get("years", ()))
        and (grade is None or _graded_at(grade_in(card, year), grade))
    ]


def _graded_at(given, step):
    return given is not None and grade_step(given) == step


def read_shelf(request, shelf, cards):
    """Return a shelf as the address asks for it, and how it came to ask.

    The one call a page makes: what to draw, and everything the controls above
    it need to say what was asked for and what else could be. What is counted as
    held is the whole shelf, never the part left after narrowing — that number
    belongs to the tab above, which names the shelf and not this reading of it.
    """
    how = arrangement(request, shelf)
    how["holds"] = len(cards)
    # Films or series is offered only to a shelf that holds both: a choice that
    # would leave the grid empty, or just as it was, is one nobody should be
    # offered. The decades and genres are those of the kind kept, for the same
    # reason.
    how["mixed"] = len({card["kind"] for card in cards}) > 1
    # Being asked to narrow to something the shelf does not hold is answered
    # with the shelf. An address is typed, kept in a bookmark and followed long
    # after the shelf it was written for has changed under it.
    if not how["mixed"]:
        how["kind"] = ""
    how.update(_facets(_of_kind(cards, how["kind"])))
    if how["decade"] not in how["decades"]:
        how["decade"] = None
    if how["genre"] not in how["genres"]:
        how["genre"] = ""
    # A year asked for and holding nothing is kept, and answered with an empty
    # grid: a link from a member's year names it on purpose, and the whole shelf
    # in its place would pass for what that year held.
    if how["year"] is not None and not how["years"]:
        how["year"] = None
    elif how["year"] is not None and how["year"] not in how["years"]:
        how["years"] = sorted([*how["years"], how["year"]], reverse=True)
    # Every step of grade, held or not, and only on the shelf where the grade on
    # a card is the account's own record of what it saw.
    how["grades"] = GRADE_STEPS if how["shelf"] == WATCHED else ()
    if how["grade"] not in how["grades"]:
        how["grade"] = None
    how["narrowed"] = bool(
        how["kind"] or how["decade"] or how["genre"] or how["year"] or how["grade"] is not None
    )
    how["asked"] = any(
        request.GET.get(key)
        for key in ("sort", "order", "kind", "decade", "genre", "year", "grade")
    )
    return arrange(_narrow(cards, how), how), how


def read_shelves(request, shelf, groups):
    """Read several grids of one page with the one form above them.

    A filmography is a grid per trade — acting, directing — and a reader narrows
    and orders all of them at once. What the form offers is drawn from every
    grid together, a title in two of them counted once.
    """
    everything = list({card["key"]: card for group in groups for card in group}.values())
    _, how = read_shelf(request, shelf, everything)
    return [arrange(_narrow(group, how), how) for group in groups], how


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
    """Describe a film as a poster on the shared grid, dated ``when``.

    Public because a peer's shelf is drawn from the same card: what a card holds
    is decided here, once, whether the row behind it came from this server's
    tables or from a note somebody else's server published.
    """
    return {
        "kind": MOVIE,
        "key": f"movie-{movie.id}",
        "href": reverse("movie_details", args=[movie.id]),
        "poster_url": movie.poster_url_card,
        "title": movie.display_title,
        "year": movie.release_date.year if movie.release_date else "",
        "when": when,
        "released": movie.release_date,
        "decade": decade_of(movie.release_date),
        "genres": movie.genres or [],
        "rating": rating,
        "tmdb_rating": movie.tmdb_vote_average,
        "minutes": movie.runtime_minutes,
    }


def show_card(show, when, *, rating=None, minutes=None):
    """Describe a series as a poster on the shared grid, dated ``when``."""
    return {
        "kind": SERIES,
        "key": f"tv-{show.id}",
        "href": show.get_absolute_url(),
        "poster_url": show.poster_url_card,
        "title": show.display_title,
        "year": show.first_air_date.year if show.first_air_date else "",
        "when": when,
        "released": show.first_air_date,
        "decade": decade_of(show.first_air_date),
        "genres": show.genres or [],
        "rating": rating,
        "tmdb_rating": show.tmdb_vote_average,
        "minutes": minutes,
    }


def show_length(show, episodes):
    """How long a whole series runs: one episode's length, as many times over."""
    if not show.episode_runtime or not episodes:
        return None
    return show.episode_runtime * episodes


def what_the_reader_made_of(reader, movie_ids, show_ids) -> tuple[dict, dict]:
    """Map each title to when ``reader`` last saw it, and to the grade they gave it.

    Keyed ``(kind, id)`` as a card's kind spells it. A list is somebody else's
    choice of things, here or on another server, and these are what the reader
    brings to it.
    """
    seen, graded = {}, {}
    if not reader.is_authenticated:
        return seen, graded
    for viewing in watched_movies(reader).filter(movie_id__in=movie_ids):
        seen[("movie", viewing.movie_id)] = viewing.watched_date
        graded[("movie", viewing.movie_id)] = viewing.rating
    wanted = set(show_ids)
    for show, when in (*watched_shows(reader), *watching_shows(reader)):
        if show.id in wanted:
            seen[("tv", show.id)] = when
    for show_id, grade in member_ratings(reader, show_ids).items():
        graded[("tv", show_id)] = grade
    return seen, graded


def _newest_first(cards):
    cards.sort(key=lambda card: recency(card["when"]), reverse=True)
    return cards


def years_seen(user, visible: tuple[str, ...] | None = None) -> dict[str, set[int]]:
    """Map each card key to the years its title was seen in.

    A film is in every year it was seen, a series in every year one of its
    episodes was — the rule the year of :mod:`moviebuff.year_review` counts by.
    A series still under way is on no shelf of things seen, so a year's figures
    can name more series than this shelf holds for it. A viewing with no date
    is in none.
    """
    years: dict[str, set[int]] = {}
    for model, field, kind, extra in (
        (Watched, "movie_id", "movie", {}),
        (TvWatch, "episode__season__show_id", "tv", {"episode__isnull": False}),
    ):
        rows = (
            narrowed(model.objects.filter(user=user, watched_date__isnull=False, **extra), visible)
            .annotate(seen_in=ExtractYear("watched_date"))
            .values_list(field, "seen_in")
            .distinct()
        )
        for pk, year in rows:
            years.setdefault(f"{kind}-{pk}", set()).add(year)
    return years


def grades_by_year(user, visible: tuple[str, ...] | None = None) -> dict[int, dict[int, float]]:
    """Map each film to the grade ``user`` gave it in each year, the last one that year.

    The grade :mod:`moviebuff.year_review` counts a film's year by, which the
    card's own — the latest ever given — need not be.
    """
    grades: dict[int, dict[int, float]] = {}
    rows = (
        narrowed(
            Watched.objects.filter(user=user, watched_date__isnull=False, rating__isnull=False),
            visible,
        )
        .annotate(seen_in=ExtractYear("watched_date"))
        .order_by(*OLDEST_FIRST)
        .values_list("movie_id", "seen_in", "rating")
    )
    for pk, year, grade in rows:
        grades.setdefault(pk, {})[year] = grade
    return grades


def watched_cards(user, visible: tuple[str, ...] | None = None):
    """A member's watched films and shows as one grid, most recently watched first.

    Ordered by the day each thing was seen, never by the day it was entered: a
    film logged today as seen in 2023 belongs among the things of 2023, and a
    show marked watched in 2023 belongs back at the top the moment a new episode
    of it is logged.
    """
    graded_in = grades_by_year(user, visible)
    cards = [
        {
            **movie_card(entry.movie, entry.watched_date, rating=entry.rating),
            "grades": graded_in.get(entry.movie_id, {}),
        }
        for entry in watched_movies(user, visible)
    ]
    shows = watched_shows(user, visible)
    show_ids = [show.id for show, _when in shows]
    grades = member_ratings(user, show_ids, visible)
    episodes = episode_totals(show_ids)
    cards += [
        {
            **show_card(
                show,
                when,
                rating=grades.get(show.id),
                minutes=show_length(show, episodes.get(show.id)),
            ),
            "grades": {},
        }
        for show, when in shows
    ]
    seen_in = years_seen(user, visible)
    for card in cards:
        card["years"] = seen_in.get(card["key"], set())
    return _newest_first(cards)


def watching_cards(user, visible: tuple[str, ...] | None = None):
    """A member's series part way through, most recently watched first.

    Shows only: a film has no middle. Ordered by the day each was last seen, the
    way the watched grid is, so tonight's series is at the top.
    """
    shows = watching_shows(user, visible)
    show_ids = [show.id for show, _when in shows]
    grades = member_ratings(user, show_ids, visible)
    episodes = episode_totals(show_ids)
    return _newest_first(
        [
            show_card(
                show,
                when,
                rating=grades.get(show.id),
                minutes=show_length(show, episodes.get(show.id)),
            )
            for show, when in shows
        ]
    )


def watchlist_cards(user, visible: tuple[str, ...] | None = None):
    """A member's wished-for films and shows as one grid, most recently added first."""
    rows = (
        narrowed(Watchlist.objects.live(), visible)
        .filter(user=user)
        .select_related("movie")
        .order_by("-added_date")
    )
    cards = [movie_card(row.movie, row.added_date) for row in rows]
    shows = watchlist_shows(user, visible)
    episodes = episode_totals([show.id for show, _when in shows])
    cards += [
        show_card(show, when, minutes=show_length(show, episodes.get(show.id)))
        for show, when in shows
    ]
    return _newest_first(cards)


def shelves_on(user, cards) -> dict[tuple[str, int], set[str]]:
    """Say which of a member's shelves each catalogue hit already sits on.

    Keyed ``(kind, tmdb_id)``, the way a search result names a title before it
    has ever been opened here, so a hit this server has never held is simply on
    none. A series reads the same shelves its member's page does — given up is
    on neither of the first two — and a film has no middle, so no "watching".
    """
    shelves: dict[tuple[str, int], set[str]] = {}
    if not user.is_authenticated:
        return shelves
    movie_ids = [card["tmdb_id"] for card in cards if card["kind"] == "movie"]
    if movie_ids:
        for tmdb_id in Watched.objects.filter(user=user, movie__tmdb_id__in=movie_ids).values_list(
            "movie__tmdb_id", flat=True
        ):
            shelves.setdefault(("movie", tmdb_id), set()).add(WATCHED)
        for tmdb_id in (
            Watchlist.objects.live()
            .filter(user=user, movie__tmdb_id__in=movie_ids)
            .values_list("movie__tmdb_id", flat=True)
        ):
            shelves.setdefault(("movie", tmdb_id), set()).add(WATCHLIST)
    show_ids = {card["tmdb_id"] for card in cards if card["kind"] == "tv"}
    if show_ids:
        for shelf, shows in (
            (WATCHED, watched_shows(user)),
            (WATCHING, watching_shows(user)),
            (WATCHLIST, watchlist_shows(user)),
        ):
            for show, _when in shows:
                if show.tmdb_id in show_ids:
                    shelves.setdefault(("tv", show.tmdb_id), set()).add(shelf)
    return shelves
