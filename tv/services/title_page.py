from __future__ import annotations

from django.core.cache import cache

from connections import browse
from moviebuff.ratings import (
    CACHE_TTL,
    MISS_TTL,
    episode_badges,
    episode_links,
    may_fetch,
    season_links,
    show_badges,
    show_links,
    tmdb_badge,
    tmdb_show_url,
    tv_cache_key,
)
from moviebuff.where_to_watch import where_to_watch


def tv_rating_strip(subject, level):
    """A TV subject's external badges for a page render, read from cache alone.

    A show is scored by Rotten Tomatoes and TMDB, an episode by TMDB; a season
    has no external source, so its strip stays empty and asks for nothing. Never
    a network call — the fragment does that.
    """
    if level == "season":
        return {"rating_badges": [], "ratings_warm": True}
    cached = cache.get(tv_cache_key(level, subject.pk))
    if cached is not None:
        return {"rating_badges": cached, "ratings_warm": True}
    if level == "show":
        placeholder = tmdb_badge(
            subject.tmdb_vote_average, subject.tmdb_vote_count, url=tmdb_show_url(subject.tmdb_id)
        )
        badges = [placeholder] if placeholder else []
    else:
        badges = []
    return {"rating_badges": badges, "ratings_warm": False}


def external_ids_of(subject):
    """The catalogue numbers a show, season or episode is filed under, as provider to value.

    A subject can hold several numbers in one catalogue: the anime ones number
    each part of a season aired in parts. The earliest is kept, the part a
    reader starts from.
    """
    ids = {}
    for external in subject.external_ids.all():
        held = ids.get(external.provider)
        if held is None or _number_order(external.value) < _number_order(held):
            ids[external.provider] = external.value
    return ids


def _number_order(value):
    # Numbers stored as text, compared as numbers: "9999" comes before "10001".
    return (len(value), value)


def show_more_at(show, ids):
    """The 'More at' links for a show: TMDB, then every catalogue that numbers it.

    ``ids`` is :func:`external_ids_of` of the show, read once by the page for this
    row and the one above it.
    """
    return show_links(tmdb_id=show.tmdb_id, ids=ids)


def season_more_at(season, show_ids):
    """The 'More at' links for a season.

    A season is asked for on the far side by its show's numbers and its own
    place under it, except by the anime catalogues, which number each season as
    a work of its own. ``show_ids`` is :func:`external_ids_of` of its show.
    """
    return season_links(
        tmdb_id=season.show.tmdb_id,
        season_number=season.season_number,
        trakt_slug=show_ids.get("trakt"),
        ids=external_ids_of(season),
    )


def episode_more_at(episode, show_ids):
    """The 'More at' links for an episode: under its show and its two numbers, then its own."""
    season = episode.season
    return episode_links(
        tmdb_id=season.show.tmdb_id,
        season_number=season.season_number,
        episode_number=episode.episode_number,
        trakt_slug=show_ids.get("trakt"),
        ids=external_ids_of(episode),
    )


def show_where_to_watch(show, ids, viewer=None):
    """Where the reader can watch a series: their own media server first, then TMDB's list."""
    return _where_to_watch(show, ids, viewer, browse.SHOW)


def season_where_to_watch(season, show_ids, viewer=None):
    """Where the reader can watch a season: their server opened at it, then the series' services.

    TMDB lists the services of a series, not of a season, so a season is offered
    where its series streams.
    """
    return _where_to_watch(
        season.show, show_ids, viewer, browse.SEASON, season=season.season_number
    )


def episode_where_to_watch(episode, show_ids, viewer=None):
    """Where the reader can watch an episode: their server opened at it, then the series'."""
    season = episode.season
    return _where_to_watch(
        season.show,
        show_ids,
        viewer,
        browse.EPISODE,
        season=season.season_number,
        episode=episode.episode_number,
    )


def _where_to_watch(show, show_ids, viewer, kind, **place):
    return where_to_watch(
        show.watch_providers,
        tmdb_page=tmdb_show_url(show.tmdb_id),
        viewer=viewer,
        own=browse.open_at(
            viewer, kind, title=show.title, ids=_show_numbers(show, show_ids), **place
        ),
    )


def _show_numbers(show, ids):
    """The numbers a show is filed under, for a media server's library.

    Three of them because a media server's library is built from whichever
    provider its owner pointed it at, and these are the three Jellyfin reads.
    Which one answers is the far side's business.
    """
    return {"tmdb": show.tmdb_id, "imdb": ids.get("imdb"), "tvdb": ids.get("tvdb")}


def tv_ratings_fetch(subject, level, *, client_ip, reach_out):
    """The fragment's badges: cache-first, and a cold fetch only if allowed and not throttled."""
    if level == "season":
        return []
    cached = cache.get(tv_cache_key(level, subject.pk))
    if cached is not None:
        return cached
    if not reach_out or not may_fetch(client_ip):
        return []
    return warm_tv_ratings(subject, level)


def warm_tv_ratings(subject, level):
    """Fetch a TV subject's strip once and cache it — the HTMX fragment's work."""
    if level == "season":
        return []
    key = tv_cache_key(level, subject.pk)
    cached = cache.get(key)
    if cached is not None:
        return cached
    badges = _tv_badges(subject, level)
    # A show's TMDB score is a row placeholder like a movie's, so a hit there is
    # an external score; an episode's score is fetched, so any badge is a hit.
    hit = any(b["source"] != "tmdb" for b in badges) if level == "show" else bool(badges)
    cache.set(key, badges, CACHE_TTL if hit else MISS_TTL)
    return badges


def _tv_badges(subject, level):
    if level == "show":
        return show_badges(
            tmdb_id=subject.tmdb_id,
            title=subject.title,
            year=getattr(subject.first_air_date, "year", None),
            vote_average=subject.tmdb_vote_average,
            vote_count=subject.tmdb_vote_count,
        )
    if level == "episode":
        show = subject.season.show
        return episode_badges(
            tmdb_id=show.tmdb_id,
            season_number=subject.season.season_number,
            episode_number=subject.episode_number,
        )
    return []
