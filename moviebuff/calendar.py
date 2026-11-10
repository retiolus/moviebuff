"""What a member's shelves have coming, as one list of days.

The shelves say what somebody cares about; the catalogue says when each of those
things arrives. This is the join, and its unit is the **release event** — a
plain dict, minted here the way :mod:`moviebuff.shelves` mints a poster card,
so that an agenda and a month grid draw one shape rather than two.

An event is computed and never stored. It is a fact about a shelf, and a shelf
changes under it every time somebody watches a title or adds one to a watchlist:
the day a film opens is worth keeping, and "the day a film Alice is waiting for
opens" is worth working out when she asks.

Four things have to be legible at a glance, and each is carried by exactly one
thing so none of them can drift: what kind of thing it is and what kind of
release, both by the glyph — a ticket, a cloud, a disc and a broadcast tower say
film-or-series by construction — which shelf it is on, by the colour the rest of
the site already gives that shelf, and when, by the day it sits under.
"""

from __future__ import annotations

import calendar as stdlib_calendar
import datetime
from urllib.parse import urlencode

from django.urls import reverse
from django.utils.formats import get_format
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from fedi.services.tv import episode_code
from moviebuff.countries import country_name
from moviebuff.facts import flag
from moviebuff.pagination import page_of
from moviebuff.shelves import MOVIE, SERIES, WATCHED, WATCHING, WATCHLIST, asked_kind
from movies.models import MovieRelease, Watchlist
from movies.selectors import films_dated_in, releases_between, watched_movies
from tv.selectors import (
    episodes_between,
    progress_includes_specials,
    watched_shows,
    watching_shows,
    watchlist_shows,
)

AGENDA = "agenda"
MONTH = "month"
# What an address that names no shape asks for. Not a shape of its own: both are
# drawn and the stylesheet keeps the one the screen has room for, because the
# server is never told how wide that screen is and the answer differs — a month
# grid is the better overview on a desk and unreadable on a phone, where what a
# calendar has to be is a list of days.
AUTO = "auto"

# What a member may add to the calendar beyond what it opens on. "Watching" is
# not among them because it is not a choice: a calendar of what is coming that
# left out the series somebody is in the middle of would be answering a
# different question.
SCOPES = (WATCHED, WATCHLIST)

# How far an agenda reaches. It is anchored on today and rolls with it — a
# month's window would leave the agenda three days long on the 28th, which is
# the one shape a list of what is coming must never take.
PAST_DAYS = 7
AHEAD_DAYS = 365

ENTRIES_PER_PAGE = 30

# How many pills fit in a day of the month grid before it stops naming them and
# says how many more there are. Four is what a phone-width cell holds.
MONTH_CELL_PILLS = 4

# The four kinds of arrival, and the one glyph each is known by. Three of them
# already say film — nothing is broadcast to a cinema, and no series is pressed
# to a disc — so the glyph carries the kind of thing as well as the kind of
# release, and no second mark is needed to tell a film from an episode.
BROADCAST = "broadcast"
RELEASE_KINDS = {
    MovieRelease.CINEMA: ("ticket-perforated", _("In cinemas")),
    MovieRelease.DIGITAL: ("cloud-arrow-down", _("Streaming")),
    MovieRelease.PHYSICAL: ("disc", _("On disc")),
    BROADCAST: ("broadcast", _("On air")),
}

# Where a title stands, as one word. Carried on the entry rather than looked up
# in a template, because it has to reach places a badge cannot go — the hover
# text of a pill in the month grid, where the shelf would otherwise be said in
# colour and nothing else. The same three msgids the badge uses, under the same
# context, so a pill and a badge can never come to say it differently.
SHELF_WORDS = {
    WATCHING: pgettext_lazy("activity badge", "Watching"),
    WATCHLIST: pgettext_lazy("activity badge", "Watchlist"),
    WATCHED: pgettext_lazy("activity badge", "Watched"),
}

# Which shelf a title is said to be on when it is honestly on two. Progress and
# intention are independent axes here, so a series can be under way and on a
# watchlist at once; a calendar has one badge to give and gives it to the
# strongest fact. Under way now beats meant to be watched, which beats finished.
_SHELF_ORDER = (WATCHING, WATCHLIST, WATCHED)


def reading(request, today):
    """Return how the address asks for the calendar to be read.

    Everything unreadable falls back rather than failing, the way
    :func:`moviebuff.shelves.arrangement` does and for the same reason: an
    address is typed, shared and kept in a bookmark long after the shelf it was
    written for has changed under it.

    An address that names none gets :data:`AUTO`, which is both shapes drawn
    once and picked between by width. So does one that names the month: a phone
    reads the calendar as the agenda and nothing else — seven columns of fifty
    pixels drew a dot per day and said nothing about what the dot was — so the
    month is a desk's shape, and asking for it is asking for what a desk shows
    anyway. The agenda, asked for, is the agenda at every width.
    """
    asked_view = request.GET.get("view", "")
    view = AGENDA if asked_view == AGENDA else AUTO
    asked = set(request.GET.getlist("scope"))
    scopes = tuple(scope for scope in SCOPES if scope in asked)
    kind = asked_kind(request)
    month = _asked_month(request.GET.get("month", ""), today)
    carried = [("scope", scope) for scope in scopes] + ([("kind", kind)] if kind else [])
    return {
        "view": view,
        # Which shapes this reading draws. Both under AUTO, so a template asks
        # these rather than comparing the view to a name it would get wrong.
        "shows_agenda": view in (AUTO, AGENDA),
        "shows_month": view in (AUTO, MONTH),
        "scopes": scopes,
        "shows_watched": WATCHED in scopes,
        "shows_watchlist": WATCHLIST in scopes,
        "kind": kind,
        # What every link that walks or reshapes the calendar takes along, so
        # that neither quietly changes what it covers. Appended to an address
        # that already names the tab.
        "carried": f"&{urlencode(carried)}" if carried else "",
        "today": today,
        "month": month,
        "previous_month": _shift_month(month, -1),
        "next_month": _shift_month(month, 1),
        "on_this_month": month == today.replace(day=1),
    }


def _asked_month(asked, today):
    """The month the address asks for, as its first day."""
    try:
        year, month = asked.split("-")
        wanted = datetime.date(int(year), int(month), 1)
    except (AttributeError, TypeError, ValueError):
        return today.replace(day=1)
    # Five years either way. Past that it is a typo or a crawler, and a calendar
    # of the year 900 is a page nobody meant to open.
    if abs(wanted.year - today.year) > 5:
        return today.replace(day=1)
    return wanted


def _shift_month(month, by):
    """The first of the month ``by`` months from ``month``."""
    index = month.year * 12 + month.month - 1 + by
    return datetime.date(index // 12, index % 12 + 1, 1)


def window(how, *, view=None):
    """The first and last day a shape of the reading covers.

    The agenda rolls with today and the grid covers the weeks it draws, so the
    two ask for different windows out of the same reading. Under :data:`AUTO`
    both are drawn, so what is fetched has to cover both — and each shape is
    then held to its own window, or an agenda would silently start five weeks
    back because the grid sharing its page draws that far.
    """
    view = view or how["view"]
    if view == MONTH:
        drawn = month_days(how["month"])
        return drawn[0], drawn[-1]
    if view == AUTO:
        grid = window(how, view=MONTH)
        rolling = window(how, view=AGENDA)
        return min(grid[0], rolling[0]), max(grid[1], rolling[1])
    today = how["today"]
    return today - datetime.timedelta(days=PAST_DAYS), today + datetime.timedelta(days=AHEAD_DAYS)


def month_days(month):
    """Every day the grid for ``month`` draws, whole weeks included.

    The week starts where the reader's language starts it — Monday in French,
    Sunday in English — which Django already knows and no page here should
    hardcode.
    """
    first_weekday = int(get_format("FIRST_DAY_OF_WEEK"))
    last = stdlib_calendar.monthrange(month.year, month.month)[1]
    lead = (_weekday(month) - first_weekday) % 7
    start = month - datetime.timedelta(days=lead)
    end = month.replace(day=last)
    end += datetime.timedelta(days=(first_weekday + 6 - _weekday(end)) % 7)
    return [start + datetime.timedelta(days=step) for step in range((end - start).days + 1)]


def _weekday(day):
    """Which day of the week it is, counted the way Django counts.

    Two conventions meet here and they are off by one: Python numbers a week
    from Monday, and ``FIRST_DAY_OF_WEEK`` numbers it from Sunday. Mixing them
    silently draws a grid one day out, which reads as a working calendar until
    somebody notices their Saturday film is on a Friday.
    """
    return (day.weekday() + 1) % 7


def weekday_heads(month):
    """The seven column heads, starting on the day the language starts on.

    Days rather than words: the template writes each in the reader's language
    with the date filter, so no list of weekday names is spelled here and none
    becomes a string somebody has to translate.
    """
    return month_days(month)[:7]


def entries(user, *, how, country):
    """Every release on ``user``'s shelves inside the window, in order.

    Ten queries whatever the shelves hold: the shelves themselves, then one
    query for the films' dates and one for the episodes. Fewer when the reading
    keeps one kind: the other kind's shelves are not read at all.
    """
    start, end = window(how)
    films, film_shelf = _films(user, how) if how["kind"] != SERIES else ({}, {})
    shows, show_shelf = _shows(user, how) if how["kind"] != MOVIE else ({}, {})
    found = _film_entries(films, film_shelf, how, country=country, start=start, end=end)
    found += _episode_entries(user, shows, show_shelf, start=start, end=end)
    found.sort(key=lambda entry: (entry["day"], entry["title"].casefold(), entry["release"]))
    return found


def _films(user, how):
    """The films on the shelves this reading covers, and which shelf each is on."""
    films, shelf = {}, {}
    if how["shows_watched"]:
        for entry in watched_movies(user):
            films[entry.movie_id] = entry.movie
            shelf[entry.movie_id] = WATCHED
    rows = Watchlist.objects.live().filter(user=user).select_related("movie")
    for row in rows:
        films[row.movie_id] = row.movie
        shelf[row.movie_id] = WATCHLIST
    return films, shelf


def _shows(user, how):
    """The series on the shelves this reading covers, and which shelf each is on."""
    shows, shelf = {}, {}
    reading_order = [(WATCHED, watched_shows if how["shows_watched"] else None)]
    reading_order.append((WATCHLIST, watchlist_shows if how["shows_watchlist"] else None))
    # Last, so that it wins: a series under way is the strongest thing a shelf
    # says about it, and the badge says one thing.
    reading_order.append((WATCHING, watching_shows))
    for state, read in reading_order:
        if read is None:
            continue
        for show, _when in read(user):
            shows[show.id] = show
            shelf[show.id] = _stronger(shelf.get(show.id), state)
    return shows, shelf


def _stronger(held, offered):
    """Which of two shelves a title is said to be on."""
    if held is None:
        return offered
    return min((held, offered), key=_SHELF_ORDER.index)


def _film_entries(films, film_shelf, how, *, country, start, end):
    """One entry per release of each film, per kind, inside the window.

    Where this server holds no date at all for a film in the reader's country,
    the three worldwide columns stand in — otherwise a calendar is empty until
    a warming pass has been round, which is days on a long watchlist. It is
    marked as the guess it is rather than being flown under the reader's flag.
    """
    if not films:
        return []
    found = []
    known = films_dated_in(films, country)
    for row in releases_between(films, country, start, end):
        found.append(
            _film_entry(row.movie, film_shelf[row.movie_id], row.kind, row.day, country=country)
        )
    for movie_id, movie in films.items():
        if movie_id in known:
            continue
        for kind, day in _worldwide(movie):
            if start <= day <= end:
                found.append(_film_entry(movie, film_shelf[movie_id], kind, day, country=""))
    if not how["shows_watchlist"]:
        # What the calendar opens on: a film is on it because it is still to
        # come. Asking for the watchlist in full is what brings back the ones
        # that already opened.
        found = [
            entry for entry in found if entry["shelf"] != WATCHLIST or entry["day"] >= how["today"]
        ]
    return found


def _worldwide(movie):
    """The three dates on the row itself, each with the kind it is."""
    return [
        (kind, day)
        for kind, day in (
            (MovieRelease.CINEMA, movie.release_date),
            (MovieRelease.DIGITAL, movie.digital_release_date),
            (MovieRelease.PHYSICAL, movie.physical_release_date),
        )
        if day
    ]


def _film_entry(movie, shelf, kind, day, *, country):
    icon, note = RELEASE_KINDS[kind]
    return {
        "key": f"movie-{movie.id}-{kind}",
        "day": day,
        "kind": MOVIE,
        "release": kind,
        "icon": icon,
        "note": note,
        "shelf": shelf,
        "shelf_said": SHELF_WORDS[shelf],
        "title": movie.display_title,
        "href": reverse("movie_details", args=[movie.id]),
        "poster_url": movie.poster_url_card,
        "detail": "",
        "where": _where(movie.watch_providers, country) if kind == MovieRelease.DIGITAL else "",
        "country": country,
        "flag": flag(country),
        "country_name": country_name(country) if country else "",
    }


def _episode_entries(user, shows, show_shelf, *, start, end):
    """One entry per episode airing in the window, and a stand-in where none is.

    A series nobody has opened a season of has no episode rows at all, and its
    ``next_air_date`` is the only forward date it carries. That stand-in is the
    difference between a useful calendar and an empty one for exactly the series
    this page exists for, so it is drawn — without an episode number, because
    there is none to give.
    """
    if not shows:
        return []
    specials = progress_includes_specials(user)
    found = []
    dated = set()
    for episode in episodes_between(shows, start, end, include_specials=specials):
        show = episode.season.show
        dated.add((show.id, episode.air_date))
        found.append(
            _episode_entry(
                show,
                show_shelf[show.id],
                episode.air_date,
                key=f"tv-{episode.pk}",
                detail=episode_code(episode.season.season_number, episode.episode_number),
                name=episode.display_name,
            )
        )
    for show_id, show in shows.items():
        coming = show.next_air_date
        if not coming or not (start <= coming <= end) or (show_id, coming) in dated:
            continue
        found.append(
            _episode_entry(
                show, show_shelf[show_id], coming, key=f"tv-{show_id}-next", detail="", name=""
            )
        )
    return found


def _episode_entry(show, shelf, day, *, key, detail, name):
    icon, note = RELEASE_KINDS[BROADCAST]
    return {
        "key": key,
        "day": day,
        "kind": SERIES,
        "release": BROADCAST,
        "icon": icon,
        "note": note,
        "shelf": shelf,
        "shelf_said": SHELF_WORDS[shelf],
        "title": show.display_title,
        "href": show.get_absolute_url(),
        "poster_url": show.poster_url_card,
        "detail": detail,
        # An episode named after its own number says nothing twice.
        "name": "" if not name or name.strip() == detail else name,
        "where": _where(show.watch_providers, "") or _first(show.networks),
        "country": "",
        "flag": "",
        "country_name": "",
    }


def _where(providers, country):
    """The one service worth naming beside a release, or nothing."""
    if not providers:
        return ""
    if country:
        return _first(providers.get(country.upper()))
    for names in providers.values():
        found = _first(names)
        if found:
            return found
    return ""


def _first(names):
    return (names or [""])[0] or ""


def agenda(request, found, *, today):
    """One screenful of the agenda, and the address that continues it.

    A flat list of entries, each carrying its own day — never nested day
    groups. What continues the list swaps a slice in beside what is already
    there, and a repeated day heading arriving as the parent of the entries
    under it is a heading that takes them away with it.
    """
    page_obj, next_page_url = page_of(request, found, ENTRIES_PER_PAGE)
    shown = list(page_obj)
    for before, entry in zip([None, *shown], shown, strict=False):
        # Blanked where it repeats the line above *within this slice*, so the
        # first entry of every continuation prints the day it starts on.
        entry["repeats_day"] = before is not None and before["day"] == entry["day"]
        # The agenda opens a week in the past, so where today is has to be said.
        # The grid marks its own cell; this is the list's half of that.
        entry["today"] = entry["day"] == today
    return page_obj, next_page_url, shown


def month_grid(found, how):
    """The month as weeks of days, each day holding what arrives on it."""
    by_day = {}
    for entry in found:
        by_day.setdefault(entry["day"], []).append(entry)
    drawn = month_days(how["month"])
    days = [
        {
            "day": day,
            "in_month": day.month == how["month"].month,
            "today": day == how["today"],
            "entries": by_day.get(day, [])[:MONTH_CELL_PILLS],
            "more": max(0, len(by_day.get(day, [])) - MONTH_CELL_PILLS),
        }
        for day in drawn
    ]
    return {
        "weeks": [days[start : start + 7] for start in range(0, len(days), 7)],
        "heads": weekday_heads(how["month"]),
        # What this month holds, not what was fetched: under AUTO the fetch
        # covered the agenda's year as well, and "Nothing this month" has to
        # mean this month.
        "holds": sum(len(by_day.get(day, [])) for day in drawn),
    }
