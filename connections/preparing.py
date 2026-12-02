"""What the settings panel will need to suggest something, fetched while a worker can.

A page may not ask TMDB and a worker may, so this runs when the event arrives.
"""

from __future__ import annotations

import logging

import requests
from django.db.models import Count

from connectors.plugin_payload import EPISODE_ITEM, MARK_PLAYED, SCROBBLE, Watch
from moviebuff import catalogue_search
from moviebuff.sensitive import Category
from moviebuff.sensitive_titles import hidden_categories, hit_categories, warned_hits
from moviebuff.viewing_dates import NEWEST_FIRST
from tv.models import TvWatch
from tv.numbering import episode_at, episode_on_tmdb
from tv.services.catalogue import TmdbUnreachable, ensure_season, ensure_show

from .models import InboxEvent, MediaServerConnection
from .unplaced import held_items, show_of

logger = logging.getLogger(__name__)

# How many titles a search found are put to a member. One is usually right, and past
# a handful they are better off searching themselves.
CANDIDATES_KEPT = 3

# How many waiting episodes one pass looks up, at a few TMDB calls each.
CROSSED_AT_ONCE = 20


def prepare(event: InboxEvent, watch: Watch) -> None:
    """Fetch what the panel will need to suggest something for this event.

    Best effort: the event is settled either way. Only for events that will be asked about.
    """
    if watch.event not in (SCROBBLE, MARK_PLAYED):
        return
    try:
        if watch.is_movie:
            _keep_candidates(event, watch.title, watch.year, "movie")
        elif watch.item_kind == EPISODE_ITEM:
            show = show_of(event.connection, watch)
            if show is None:
                _keep_candidates(event, watch.series_title, None, "tv")
            else:
                open_what_a_suggestion_reads(event.connection, show, watch)
    except (TmdbUnreachable, requests.RequestException, ValueError) as error:
        logger.warning(
            "Could not prepare a suggestion for media server event %s: %s",
            event.pk,
            type(error).__name__,
        )


def cross_what_waits(connection: MediaServerConnection) -> None:
    """Look again for where waiting episodes belong, which TMDB may have said since.

    TMDB publishes a "Seasons" group late, and an event is looked up only the day it arrives.
    Raises :class:`~tv.services.catalogue.TmdbUnreachable` when TMDB could not say.
    """
    items, _others = held_items(connection)
    looked_up = 0
    for item in items.values():
        watch = item.watch
        if not item.still_watched or watch.season_number is None or watch.episode_number is None:
            continue
        # Counted past this test, or a series nobody here knows would use up the pass
        # every day and leave the ones behind it waiting for good.
        show = show_of(connection, watch)
        if show is None:
            continue
        episode_at(
            show=show, season_number=watch.season_number, episode_number=watch.episode_number
        )
        looked_up += 1
        if looked_up >= CROSSED_AT_ONCE:
            return


def _keep_candidates(event, title, year, kind) -> None:
    if not title:
        return
    query = f"{title} {year}" if year else title
    adult = Category.PORNOGRAPHY not in hidden_categories(event.connection.user)
    found = catalogue_search.find(
        query, kind, wanted=CANDIDATES_KEPT, spend=lambda: True, adult=adult
    )
    hits = found.hits[:CANDIDATES_KEPT]
    shown = {
        (card["kind"], card["tmdb_id"])
        for card in warned_hits(
            [
                {
                    "kind": hit.get("media_type") or kind,
                    "tmdb_id": hit.get("id"),
                    "categories": hit_categories(hit),
                }
                for hit in hits
            ],
            event.connection.user,
        )
    }
    event.candidates = [
        candidate_from(hit)
        for hit in hits
        if (hit.get("media_type") or kind, hit.get("id")) in shown
    ]
    InboxEvent.objects.filter(pk=event.pk).update(candidates=event.candidates)


def candidate_from(hit: dict) -> dict:
    """Keep what a search hit is shown by."""
    day = hit.get("release_date") or hit.get("first_air_date") or ""
    return {
        "tmdb_id": hit.get("id"),
        "title": str(hit.get("title") or hit.get("name") or "")[:200],
        "year": day[:4] if isinstance(day, str) else "",
        "poster_path": str(hit.get("poster_path") or "")[:100],
    }


def open_what_a_suggestion_reads(connection, show, watch) -> None:
    """Bring in the episodes a suggestion or a choice by hand would be read from.

    Each season only once, since one held with episodes in it is not read again.
    """
    show = ensure_show(show.tmdb_id) or show
    unopened = show.seasons.annotate(held=Count("episodes")).filter(held=0)
    for season in unopened:
        ensure_season(show, season.season_number)
    last = (
        TvWatch.objects.filter(
            user=connection.user, episode__season__show=show, episode__season__season_number__gt=0
        )
        .select_related("episode__season")
        .order_by(*NEWEST_FIRST)
        .first()
    )
    if last is not None:
        # The rows may be short of what aired last night, which is the very episode
        # a member keeping up with a series is about to be offered.
        episode_on_tmdb(
            show=show,
            season_number=last.episode.season.season_number,
            episode_number=last.episode.episode_number + 1,
        )
