"""What an account has seen, as one grid of posters read into one card shape."""

from __future__ import annotations

import math
from operator import itemgetter

from django.db.models.functions import ExtractYear
from django.template.defaultfilters import floatformat
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from moviebuff.catalogue_language import genre_name
from moviebuff.viewing_dates import recency, watched_day
from moviebuff.visibility import narrowed
from movies.models import Watched, Watchlist
from movies.selectors import watched_movies
from tv.models import TvShow, TvWatch
from tv.selectors import (
    episode_totals,
    latest_watch_days,
    member_ratings,
    shows_shelved,
    watched_shows,
    watching_shows,
    watchlist_shows,
)

# "Watching" is its own shelf: a series is only watched once every announced episode has been seen.
WATCHED = "watched"
WATCHING = "watching"
WATCHLIST = "watchlist"
# A list somebody made, read with a shelf's controls; nothing of it is kept in ``tab``.
LIST = "list"
# A peer's list, read off its post: it says nothing of when a title was added.
REMOTE_LIST = "remote_list"
# Everything somebody worked on, read off TMDB: it gives no running time.
FILMOGRAPHY = "filmography"
PROFILE_SHELVES = (WATCHED, WATCHING, WATCHLIST)

# Half-star steps, highest first; a series' mean grade between two reads as the nearer one.
GRADE_STEPS = tuple(step / 2 for step in range(10, 0, -1))

# Posters per screenful of shelf.
POSTERS_PER_PAGE = 12
# Rows, not posters, so a list is not cut every dozen entries.
LIST_ROWS_PER_PAGE = 100

# What a shelf can be read by; the first is the shelf's own order, named after the shelf.
RECENT = "recent"
TITLE = "title"
RELEASED = "released"
RATING = "rating"
# The catalogue's average exists for every title: on a watchlist it is the only grade there is.
TMDB_RATING = "tmdb"
LENGTH = "length"
# Readings a list has and a shelf does not: its editors' order, and when the reader last saw each
# title.
POSITION = "position"
SEEN = "seen"
# TMDB grader count: a filmography opens on what somebody is known for, rarely the newest.
KNOWN = "known"

ASCENDING = "asc"
DESCENDING = "desc"

# The two views: the titles on a shelf, or the entries it was built from.
POSTERS = "posters"
ACTIVITY = "activity"

# The kinds a shelf holds, as a card and the address name them.
MOVIE = "movie"
SERIES = "tv"
KINDS = (MOVIE, SERIES)
KIND_NAMES = {MOVIE: _("Movies"), SERIES: _("Series")}


def shelf_view(request, shelf):
    """Return which shelf is being read and which of its two views is asked for."""
    asked = request.GET.get("view", "")
    # Only a profile shelf was built from entries.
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

# Default direction: a date, a grade and a length open on the largest, a name on its first letter.
_OPENS_ON_LARGEST = frozenset({RECENT, RELEASED, RATING, TMDB_RATING, LENGTH, SEEN, KNOWN})

_LABELS = {
    TITLE: _("Name"),
    RELEASED: _("Release date"),
    # Not "your rating": the grid also draws other accounts, where the grade on a card is theirs.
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
# On a list the only grade to order by is the reader's own.
_LIST_LABELS = {RATING: _("Your rating")}


def _offered(shelf, *, signed_in=False):
    """Return the orderings a shelf can be read in, its own order first.

    The account's own grade is left off a watchlist: nothing there is graded.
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

    Unreadable values fall back: an address outlives the shelf it was written for.
    """
    signed_in = request.user.is_authenticated
    offered = _offered(shelf, signed_in=signed_in)
    sort = request.GET.get("sort", "")
    if sort not in offered:
        sort = offered[0]
    order = request.GET.get("order", "")
    if order not in (ASCENDING, DESCENDING):
        order = _opening_order(sort)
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


def _opening_order(sort):
    """Which way round an ordering reads before anybody says."""
    return DESCENDING if sort in _OPENS_ON_LARGEST else ASCENDING


def _summary(how):
    """Name what a reading changed from the shelf as it opens, for the folded controls."""
    parts = []
    if how["kind"]:
        parts.append(KIND_NAMES[how["kind"]])
    if how["year"] is not None:
        parts.append(str(how["year"]))
    if how["grade"] is not None:
        parts.append(f"{floatformat(how['grade'], -1)} ★")
    if how["decade"] is not None:
        parts.append(gettext("%(decade)ss") % {"decade": how["decade"]})
    if how["genre"]:
        parts.append(genre_name(how["genre"]))
    options = how["options"]
    label = next(option["label"] for option in options if option["key"] == how["sort"])
    # Without the arrow, a flipped shelf would read as the one it opens on.
    if how["order"] != _opening_order(how["sort"]):
        parts.append(format_lazy("{} {}", label, "↓" if how["descending"] else "↑"))
    elif how["sort"] != options[0]["key"]:
        parts.append(label)
    return parts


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
    """Return the decades, genres and years a shelf holds, so no choice leaves it empty."""
    return {
        "decades": sorted(
            {card["decade"] for card in cards if card["decade"] is not None}, reverse=True
        ),
        # The reader's order, not TMDB's sort order.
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


def grade_in(card):
    """The grade a card stands for: a film's one grade, whichever viewing holds it."""
    return card.get("grade", card["rating"])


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
        and (grade is None or _graded_at(grade_in(card), grade))
    ]


def _graded_at(given, step):
    return given is not None and grade_step(given) == step


def read_shelf(request, shelf, cards):
    """Return a shelf as the address asks for it, and how it came to ask.

    The held count is the whole shelf, never what is left after narrowing.
    """
    how = arrangement(request, shelf)
    how["holds"] = len(cards)
    # Films or series is offered only to a shelf holding both; decades and genres are those of the
    # kind kept.
    how["mixed"] = len({card["kind"] for card in cards}) > 1
    # Narrowing to something the shelf does not hold is answered with the shelf: addresses outlive
    # shelves.
    if not how["mixed"]:
        how["kind"] = ""
    how.update(_facets(_of_kind(cards, how["kind"])))
    if how["decade"] not in how["decades"]:
        how["decade"] = None
    if how["genre"] not in how["genres"]:
        how["genre"] = ""
    # A year asked for that holds nothing gives an empty grid, never the whole shelf.
    if how["year"] is not None and not how["years"]:
        how["year"] = None
    elif how["year"] is not None and how["year"] not in how["years"]:
        how["years"] = sorted([*how["years"], how["year"]], reverse=True)
    # Every step, held or not, and only where a card's grade is the account's own record.
    how["grades"] = GRADE_STEPS if how["shelf"] == WATCHED else ()
    if how["grade"] not in how["grades"]:
        how["grade"] = None
    how["narrowed"] = bool(
        how["kind"] or how["decade"] or how["genre"] or how["year"] or how["grade"] is not None
    )
    how["summary"] = _summary(how)
    how["asked"] = any(
        request.GET.get(key)
        for key in ("sort", "order", "kind", "decade", "genre", "year", "grade")
    )
    return arrange(_narrow(cards, how), how), how


def read_shelves(request, shelf, groups):
    """Read several grids of one page with the one form above them, a title in two counted once."""
    everything = list({card["key"]: card for group in groups for card in group}.values())
    _, how = read_shelf(request, shelf, everything)
    return [arrange(_narrow(group, how), how) for group in groups], how


def arrange(cards, how):
    """Return the cards read the way ``how`` asks, what cannot be read last.

    A film with no recorded length is not the shortest, nor an ungraded show the worst.
    """
    read = _READ[how["sort"]]
    known = [card for card in cards if read(card) is not None]
    unknown = [card for card in cards if read(card) is None]
    for group in (known, unknown):
        group.sort(key=_by_name)
    # Two passes: reversing a compound key would reverse the A-to-Z tie-break too.
    known.sort(key=read, reverse=how["descending"])
    return known + unknown


def card_key(kind: str, pk: int) -> str:
    """Name a title the way its card does: unique across films and series."""
    return f"{kind}-{pk}"


# What :func:`movie_card` reads of a film; anything else would be read again, one film at a time.
CARD_FIELDS = (
    "id",
    "title",
    "original_title",
    "original_language",
    "translations",
    "release_date",
    "genres",
    "tmdb_poster_path",
    "tmdb_vote_average",
    "runtime",
    "sensitive_categories",
)


def with_card_fields(rows, *fields):
    """Load ``fields`` of each row and only what its film's card reads."""
    return rows.only(*fields, *(f"movie__{field}" for field in CARD_FIELDS))


def addresses(name):
    """Return a function giving the address ``name`` has for an id, reversed only once."""
    marker = 2**31 - 1
    template = reverse(name, args=[marker])
    return lambda pk: template.replace(str(marker), str(pk), 1)


def movie_card(movie, when, *, rating=None, address=None):
    """Describe a film as a poster on the shared grid, dated ``when``.

    Public because a peer's shelf is drawn from the same card. ``address`` comes from
    :func:`addresses` when one shelf draws many.
    """
    return {
        "kind": MOVIE,
        "id": movie.id,
        "key": card_key(MOVIE, movie.id),
        "href": address(movie.id) if address else reverse("movie_details", args=[movie.id]),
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
        "categories": movie.sensitive_categories or [],
    }


def show_card(show, when, *, rating=None, minutes=None):
    """Describe a series as a poster on the shared grid, dated ``when``."""
    return {
        "kind": SERIES,
        "id": show.id,
        "key": card_key(SERIES, show.id),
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
        "categories": show.sensitive_categories or [],
    }


def show_length(show, episodes):
    """How long a whole series runs: one episode's length, as many times over."""
    if not show.episode_runtime or not episodes:
        return None
    return show.episode_runtime * episodes


def what_the_reader_made_of(reader, movie_ids, show_ids) -> tuple[dict, dict]:
    """Map each title to the day ``reader`` last saw it and their grade, keyed ``(kind, id)``."""
    seen, graded = {}, {}
    if not reader.is_authenticated:
        return seen, graded
    for viewing in watched_movies(reader).filter(movie_id__in=movie_ids):
        seen[("movie", viewing.movie_id)] = viewing.watched_day
        graded[("movie", viewing.movie_id)] = viewing.grade
    wanted = set(show_ids)
    days = latest_watch_days(reader, wanted)
    for show, when in (*watched_shows(reader), *watching_shows(reader)):
        if show.id in wanted:
            # A series nobody dated a viewing of stands on the day it was shelved.
            shelved = timezone.localdate(when) if when else None
            seen[("tv", show.id)] = days.get(show.id, shelved)
    for show_id, grade in member_ratings(reader, show_ids).items():
        graded[("tv", show_id)] = grade
    return seen, graded


def _newest_first(cards):
    cards.sort(key=lambda card: recency(card["when"]), reverse=True)
    return cards


def years_seen(user, visible: tuple[str, ...] | None = None) -> dict[str, set[int]]:
    """Map each card key to the years its title was seen in, as :mod:`moviebuff.year_review` does.

    A series still under way is on no watched shelf, so a year can name more series than it holds.
    """
    years: dict[str, set[int]] = {}
    for model, field, kind, extra in (
        (Watched, "movie_id", "movie", {}),
        (TvWatch, "episode__season__show_id", "tv", {"episode__isnull": False}),
    ):
        rows = (
            narrowed(model.objects.filter(user=user, watched_date__isnull=False, **extra), visible)
            .annotate(seen_in=ExtractYear(watched_day()))
            .values_list(field, "seen_in")
            .distinct()
        )
        for pk, year in rows:
            years.setdefault(f"{kind}-{pk}", set()).add(year)
    return years


def film_grades(user, visible: tuple[str, ...] | None = None) -> dict[int, float]:
    """Map each film to the one grade ``user`` gave it, whichever viewing holds it."""
    return dict(
        narrowed(Watched.objects.filter(user=user, rating__isnull=False), visible).values_list(
            "movie_id", "rating"
        )
    )


def watched_cards(user, visible: tuple[str, ...] | None = None):
    """A member's watched films and shows as one grid, most recently watched first.

    Ordered by the day seen, not entered: a film logged today as seen in 2023 belongs among 2023.
    """
    graded = film_grades(user, visible)
    address = addresses("movie_details")
    cards = [
        {
            **movie_card(entry.movie, entry.watched_date, rating=entry.grade, address=address),
            "grade": graded.get(entry.movie_id),
        }
        for entry in with_card_fields(watched_movies(user, visible), "watched_date", "movie")
    ]
    shows = watched_shows(user, visible)
    show_ids = [show.id for show, _when in shows]
    grades = member_ratings(user, show_ids, visible)
    episodes = episode_totals(show_ids)
    cards += [
        show_card(
            show,
            when,
            rating=grades.get(show.id),
            minutes=show_length(show, episodes.get(show.id)),
        )
        for show, when in shows
    ]
    seen_in = years_seen(user, visible)
    for card in cards:
        card["years"] = seen_in.get(card["key"], set())
    return _newest_first(cards)


def watching_cards(user, visible: tuple[str, ...] | None = None):
    """A member's series part way through, most recently watched first; a film has no middle."""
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
    rows = with_card_fields(
        narrowed(Watchlist.objects.live(), visible)
        .filter(user=user)
        .select_related("movie")
        .order_by("-added_date"),
        "added_date",
        "movie",
    )
    address = addresses("movie_details")
    cards = [movie_card(row.movie, row.added_date, address=address) for row in rows]
    shows = watchlist_shows(user, visible)
    episodes = episode_totals([show.id for show, _when in shows])
    cards += [
        show_card(show, when, minutes=show_length(show, episodes.get(show.id)))
        for show, when in shows
    ]
    return _newest_first(cards)


def shelves_on(user, cards, *, by="tmdb_id") -> dict[tuple[str, int], set[str]]:
    """Say which of a member's shelves each card sits on, keyed ``(kind, card[by])``.

    A hit this server never held is on none; a film has no middle, so no "watching".
    """
    shelves: dict[tuple[str, int], set[str]] = {}
    if not user.is_authenticated:
        return shelves
    movie_ids = [card[by] for card in cards if card["kind"] == "movie"]
    if movie_ids:
        for movie_id in Watched.objects.filter(
            user=user, **{f"movie__{by}__in": movie_ids}
        ).values_list(f"movie__{by}", flat=True):
            shelves.setdefault(("movie", movie_id), set()).add(WATCHED)
        for movie_id in (
            Watchlist.objects.live()
            .filter(user=user, **{f"movie__{by}__in": movie_ids})
            .values_list(f"movie__{by}", flat=True)
        ):
            shelves.setdefault(("movie", movie_id), set()).add(WATCHLIST)
    show_keys = {card[by] for card in cards if card["kind"] == "tv"}
    if show_keys:
        keyed = (
            {pk: pk for pk in show_keys}
            if by == "id"
            else dict(TvShow.objects.filter(**{f"{by}__in": show_keys}).values_list("id", by))
        )
        held = shows_shelved(user, list(keyed))
        for shelf, show_ids in zip((WATCHED, WATCHING, WATCHLIST), held, strict=True):
            for show_id in show_ids:
                shelves.setdefault(("tv", keyed[show_id]), set()).add(shelf)
    return shelves


def reader_badge(shelves) -> str:
    """The one badge a card wears for its reader, the furthest of their shelves holding it."""
    return next((shelf for shelf in (WATCHED, WATCHING, WATCHLIST) if shelf in shelves), "")


def badge_for_reader(reader, cards) -> None:
    """Badge each card of a shelf grid with what ``reader`` made of its title."""
    on = shelves_on(reader, cards, by="id")
    for card in cards:
        card["shelf"] = reader_badge(on.get((card["kind"], card["id"]), set()))
