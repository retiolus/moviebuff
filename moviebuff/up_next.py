"""The next episode of each series under way, and what on the watchlist just came out."""

from __future__ import annotations

import datetime

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils import timezone

from fedi.services.tv import episode_code, names_only_the_number
from moviebuff.calendar import film_entries
from moviebuff.calendar_choices import RELEASE_KINDS
from moviebuff.calendar_freshness import queue_warm
from moviebuff.countries import reference_country
from moviebuff.shelves import WATCHLIST
from movies.selectors import unseen_on_watchlist
from tv.models import TvProgress
from tv.next_up import first_episodes, next_up
from tv.selectors import progressed_shows, watching_shows, watchlist_shows

JUST_OUT_DAYS = 30

_STARTED = (TvProgress.WATCHING, TvProgress.WATCHED, TvProgress.DROPPED)


@login_required
def up_next(request):
    user = request.user
    queue_warm(user)
    country = reference_country(getattr(user, "userprofile", None), request.LANGUAGE_CODE)
    return render(
        request,
        "moviebuff/up_next.html",
        {
            "under_way": under_way(user),
            "just_out": just_out(user, country=country),
        },
    )


def under_way(user) -> list[dict]:
    """Each series the member is watching with something out next, most recently watched first."""
    watching = watching_shows(user)
    found = next_up(user, [show.id for show, _when in watching])
    watching.sort(key=_most_recent_first)
    return [_row(show, found[show.id]) for show, _when in watching if show.id in found]


def _row(show, found):
    episode = found.episode
    code = name = ""
    if episode is not None:
        code = episode_code(episode.season.season_number, episode.episode_number)
        name = episode.display_name
        if names_only_the_number(name, episode.episode_number):
            name = ""
    return {
        "show": show,
        "episode": episode,
        "season": found.season,
        "code": code,
        "name": name,
        "behind": found.behind,
    }


def _most_recent_first(pair):
    _show, when = pair
    return (when is None, -when.timestamp() if when else 0)


def just_out(user, *, country) -> list[dict]:
    """What on the member's watchlist came out lately and is not started, newest first."""
    today = timezone.localdate()
    since = today - datetime.timedelta(days=JUST_OUT_DAYS)
    found = _films_just_out(user, country=country, since=since, today=today)
    found += _series_just_out(user, since=since, today=today)
    found.sort(key=lambda item: (-item["day"].toordinal(), item["title"].casefold()))
    return found


def _films_just_out(user, *, country, since, today):
    films = unseen_on_watchlist(user)
    latest = {}
    entries = film_entries(
        films, dict.fromkeys(films, WATCHLIST), country=country, start=since, end=today
    )
    for entry in entries:
        movie_id = entry["movie_id"]
        if movie_id not in latest or entry["day"] > latest[movie_id]["day"]:
            latest[movie_id] = entry
    return [
        {
            "key": entry["key"],
            "title": entry["title"],
            "href": entry["href"],
            "poster_url": entry["poster_url"],
            "day": entry["day"],
            "icon": entry["icon"],
            "note": entry["note"],
            "flag": entry["flag"],
            "country_name": entry["country_name"],
            "first": None,
        }
        for entry in latest.values()
    ]


def _series_just_out(user, *, since, today):
    started = set(progressed_shows(user, _STARTED))
    shows = [
        show
        for show, _when in watchlist_shows(user)
        if show.id not in started
        and show.first_air_date is not None
        and since <= show.first_air_date <= today
    ]
    firsts = first_episodes([show.id for show in shows]) if shows else {}
    icon, note = RELEASE_KINDS["broadcast"]
    return [
        {
            "key": f"tv-{show.id}",
            "title": show.display_title,
            "href": show.get_absolute_url(),
            "poster_url": show.poster_url_card,
            "day": show.first_air_date,
            "icon": icon,
            "note": note,
            "flag": "",
            "country_name": "",
            "first": firsts.get(show.id),
        }
        for show in shows
    ]
