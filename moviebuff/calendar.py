"""What a member's shelves have coming, as a list of release events (plain dicts, never stored)."""

from __future__ import annotations

import calendar as stdlib_calendar
import datetime
from urllib.parse import urlencode

from django.urls import reverse
from django.utils.formats import get_format

from fedi.services.tv import episode_code
from moviebuff.calendar_choices import (
    BROADCAST,
    FILM_RELEASES,
    PICKED,
    RELEASE_FIELD,
    RELEASE_KINDS,
    SHELF_FIELD,
    SHELF_WORDS,
    asked_choices,
    choice_rows,
    summary,
)
from moviebuff.facts import flag
from moviebuff.iso_names import country_name
from moviebuff.pagination import page_of
from moviebuff.sensitive_titles import shown_to
from moviebuff.shelves import MOVIE, SERIES, WATCHED, WATCHING, WATCHLIST
from moviebuff.where_to_watch import watch_offers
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
# Both shapes are drawn and the stylesheet keeps the one the screen has room for: the server never
# knows the width.
AUTO = "auto"

# Anchored on today and rolling: a month window would leave the agenda three days long on the 28th.
PAST_DAYS = 7
AHEAD_DAYS = 365

ENTRIES_PER_PAGE = 30

# Pills per day of the month grid before "N more"; four fit a phone-width cell.
MONTH_CELL_PILLS = 4

# One badge per title on two shelves: under way beats meant to be watched, which beats finished.
_SHELF_ORDER = (WATCHING, WATCHLIST, WATCHED)


def reading(request, today, saved):
    """Return how the address asks for the calendar to be read; unreadable values fall back.

    Without choices of its own the address reads the ``saved`` ones. The month is a desk's shape:
    asking for it gives :data:`AUTO`, which picks by width.
    """
    asked_view = request.GET.get("view", "")
    releases, shelves = asked_choices(request.GET) if PICKED in request.GET else saved
    return _reading(
        view=AGENDA if asked_view == AGENDA else AUTO,
        releases=releases,
        shelves=shelves,
        saved=saved,
        month=_asked_month(request.GET.get("month", ""), today),
        today=today,
    )


def subscribed_reading(today, saved):
    """The reading a subscribed calendar app gets: the agenda of the ``saved`` choices."""
    releases, shelves = saved
    return _reading(
        view=AGENDA,
        releases=releases,
        shelves=shelves,
        saved=saved,
        month=today.replace(day=1),
        today=today,
    )


def _reading(*, view, releases, shelves, saved, month, today):
    differs = (releases, shelves) != tuple(saved)
    carried = [(PICKED, "1")] if differs else []
    if differs:
        carried += [(RELEASE_FIELD, kind) for kind in releases]
        carried += [(SHELF_FIELD, shelf) for shelf in shelves]
    return {
        "view": view,
        # Which shapes this reading draws: both under AUTO.
        "shows_agenda": view in (AUTO, AGENDA),
        "shows_month": view in (AUTO, MONTH),
        "releases": releases,
        "shelves": shelves,
        "choices": choice_rows(releases, shelves),
        "differs": differs,
        "summary": summary(releases, shelves, saved),
        # What every link that walks or reshapes the calendar takes along.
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
    # Five years either way; past that it is a typo or a crawler.
    if abs(wanted.year - today.year) > 5:
        return today.replace(day=1)
    return wanted


def _shift_month(month, by):
    """The first of the month ``by`` months from ``month``."""
    index = month.year * 12 + month.month - 1 + by
    return datetime.date(index // 12, index % 12 + 1, 1)


def window(how, *, view=None):
    """The first and last day a shape of the reading covers.

    Under :data:`AUTO` the fetch covers both shapes, each held to its own window.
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
    """Every day the grid for ``month`` draws, whole weeks included."""
    first_weekday = int(get_format("FIRST_DAY_OF_WEEK"))
    last = stdlib_calendar.monthrange(month.year, month.month)[1]
    lead = (_weekday(month) - first_weekday) % 7
    start = month - datetime.timedelta(days=lead)
    end = month.replace(day=last)
    end += datetime.timedelta(days=(first_weekday + 6 - _weekday(end)) % 7)
    return [start + datetime.timedelta(days=step) for step in range((end - start).days + 1)]


def _weekday(day):
    """Which day of the week it is, counted the way Django counts.

    Python counts from Monday, ``FIRST_DAY_OF_WEEK`` from Sunday: mixing them is a day out.
    """
    return (day.weekday() + 1) % 7


def weekday_heads(month):
    """The seven column heads, as days: the template writes each in the reader's language."""
    return month_days(month)[:7]


def entries(user, *, how, country, leave_out_hidden=False):
    """Every release on ``user``'s shelves inside the window, in order, in ten queries at most.

    ``leave_out_hidden`` drops the kinds hidden from ``user``, as for a reader who is not them.
    """
    start, end = window(how)
    releases, shelves = how["releases"], how["shelves"]
    reads_films = any(kind in releases for kind in FILM_RELEASES)
    films, film_shelf = _films(user, shelves) if reads_films else ({}, {})
    shows, show_shelf = _shows(user, shelves) if BROADCAST in releases else ({}, {})
    if leave_out_hidden:
        films = {pk: movie for pk, movie in films.items() if shown_to(user, movie)}
        shows = {pk: show for pk, show in shows.items() if shown_to(user, show)}
    found = [
        entry
        for entry in film_entries(films, film_shelf, country=country, start=start, end=end)
        # The watchlist brings only films still to come.
        if entry["release"] in releases
        and (entry["shelf"] != WATCHLIST or entry["day"] >= how["today"])
    ]
    found += _episode_entries(user, shows, show_shelf, start=start, end=end)
    found.sort(key=lambda entry: (entry["day"], entry["title"].casefold(), entry["release"]))
    return found


def _films(user, shelves):
    """The films on ``shelves``, and which shelf each is on."""
    films, shelf = {}, {}
    if WATCHED in shelves:
        for entry in watched_movies(user):
            films[entry.movie_id] = entry.movie
            shelf[entry.movie_id] = WATCHED
    if WATCHLIST in shelves:
        rows = Watchlist.objects.live().filter(user=user).select_related("movie")
        for row in rows:
            films[row.movie_id] = row.movie
            shelf[row.movie_id] = WATCHLIST
    return films, shelf


def _shows(user, shelves):
    """The series on ``shelves``, and which shelf each is on."""
    shows, shelf = {}, {}
    # Watching last, so that it wins: a series under way is the strongest fact a shelf holds.
    readers = ((WATCHED, watched_shows), (WATCHLIST, watchlist_shows), (WATCHING, watching_shows))
    for state, read in readers:
        if state not in shelves:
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


def film_entries(films, film_shelf, *, country, start, end):
    """One entry per release of each film, per kind, inside the window.

    Without a date for the reader's country the worldwide columns stand in, marked as a guess.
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
        "movie_id": movie.id,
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

    A series with no episode rows has only ``next_air_date``, drawn without an episode number.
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
        "name": "" if not name or name.strip() == detail else name,
        "where": _where(show.watch_providers, "") or _first(show.networks),
        "country": "",
        "flag": "",
        "country_name": "",
    }


def _where(providers, country):
    """The one service worth naming beside a release, or nothing."""
    for code in [country] if country else list(providers or {}):
        offers = watch_offers(providers, code)
        if offers:
            return offers[0]["name"]
    return ""


def _first(names):
    return (names or [""])[0] or ""


def agenda(request, found, *, today):
    """One screenful of the agenda, and the address that continues it.

    A flat list, never nested day groups: a continuation swaps a slice in beside what is there.
    """
    page_obj, next_page_url = page_of(request, found, ENTRIES_PER_PAGE)
    shown = list(page_obj)
    for before, entry in zip([None, *shown], shown, strict=False):
        # Blanked where it repeats the line above within this slice, so a continuation prints its
        # first day.
        entry["repeats_day"] = before is not None and before["day"] == entry["day"]
        # The agenda opens a week in the past, so where today is has to be said.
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
        # What this month holds, not what was fetched: under AUTO the fetch covers the agenda's year
        # too.
        "holds": sum(len(by_day.get(day, [])) for day in drawn),
    }
