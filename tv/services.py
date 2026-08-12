"""Writes over the TV catalogue: ingest it from TMDB, converge its identity, and
record what a member shelves and logs.

Ingestion is bounded on purpose. A show page reads the show and its season list
in one TMDB call; a season page reads that season's episodes in one more. Nothing
walks a whole series in a request — the per-episode external-id enrichment the
design leans on for the scrobble bridge is a Phase 3 Celery job, not this.
"""

from __future__ import annotations

import datetime

import requests
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from connectors.tmdb_connector import TMDbConnector

from .models import (
    CANONICAL_PROVIDERS,
    TvEpisode,
    TvExternalId,
    TvSeason,
    TvShelf,
    TvShow,
    TvWatch,
    subject_field,
)

# A show already read from TMDB within this window is served from the database
# rather than fetched again, the way the movie page treats its own freshness.
CATALOGUE_TTL = datetime.timedelta(hours=24)


def remember_external_id(subject, provider, value):
    """Record that ``provider``/``value`` names ``subject``, idempotently.

    The convergence :func:`~fedi.services.movies.remember_alias` does for movies:
    an id seen once is filed against the subject it named, so it resolves next
    time without asking. The first binding wins — a later call offering the same
    ``(provider, value)`` for a different subject returns the existing row
    unchanged, since ``(provider, value)`` is what an id names one thing means.

    The canonical anchors are refused here: they belong on the row's own unique
    column, never on the secondary table, and the resolver reads them only there.
    """
    if not provider or value in (None, ""):
        return None
    if provider in CANONICAL_PROVIDERS:
        raise ValueError(f"{provider!r} is a canonical anchor, not a secondary id")
    field = subject_field(subject)
    external, _ = TvExternalId.objects.get_or_create(
        provider=provider,
        value=str(value),
        defaults={field: subject},
    )
    return external


# --- Catalogue ingestion from TMDB ------------------------------------------


def ensure_show(tmdb_id, *, connector=None):
    """Return the canonical :class:`TvShow` for ``tmdb_id``, fetching if needed.

    A fresh row is served straight from the database. A missing or stale one is
    read from TMDB in a single call — details, its season summaries and its show
    level external ids — and never one call per season. Returns ``None`` only
    when the show is unknown here and TMDB cannot be reached.
    """
    show = TvShow.objects.filter(tmdb_id=tmdb_id).first()
    if show is not None and not _show_is_stale(show):
        return show
    data = _fetch(lambda c: c.get_tv_details(tmdb_id, append="external_ids"), connector)
    if data is None:
        return show
    show = _upsert_show(tmdb_id, data)
    _upsert_seasons(show, data.get("seasons") or [])
    _remember_show_ids(show, data.get("external_ids") or {})
    return show


def ensure_season(show, season_number, *, connector=None):
    """Return ``show``'s season, fetching its episodes the first time it is asked.

    The season row itself may already exist from the show's summary; its episodes
    are read only when the season is opened, in one TMDB call. Returns ``None``
    when the season is unknown and TMDB cannot be reached.
    """
    season = TvSeason.objects.filter(show=show, season_number=season_number).first()
    if season is not None and _season_is_current(season):
        return season
    data = _fetch(
        lambda c: c.get_tv_season_details(show.tmdb_id, season_number), connector
    )
    if data is None:
        return season
    season = _upsert_season(show, season_number, data)
    _upsert_episodes(season, data.get("episodes") or [])
    return season


def _season_is_current(season):
    """Say whether every episode TMDB gives the season is already catalogued.

    Episodes ingest lazily, so a season with none yet is fetched, and one holding
    fewer rows than TMDB says it has is fetched again — which is how a still-airing
    show picks up newly aired episodes once a show refresh has bumped the count.
    """
    catalogued = season.episodes.count()
    if catalogued == 0:
        return False
    return not season.episode_count or catalogued >= season.episode_count


def ensure_episode(show, season_number, episode_number, *, connector=None):
    """Return one canonical episode, ingesting its season if that is what it takes."""
    season = ensure_season(show, season_number, connector=connector)
    if season is None:
        return None
    return season.episodes.filter(episode_number=episode_number).first()


def _show_is_stale(show):
    return not show.title or timezone.now() - show.updated_at > CATALOGUE_TTL


def _fetch(call, connector):
    """Run one TMDB read, returning ``None`` rather than failing the request.

    TMDB is a third party across the internet; a page that already knows most of
    what it shows must not 500 because a refresh timed out.
    """
    connector = connector or TMDbConnector(api_key=settings.TMDB_API_KEY)
    try:
        return call(connector)
    except (requests.RequestException, ValueError):
        return None


def _upsert_show(tmdb_id, data):
    show, _ = TvShow.objects.update_or_create(
        tmdb_id=tmdb_id,
        defaults={
            "title": data.get("name") or "",
            "overview": data.get("overview") or "",
            # TMDB sends "" for a date it does not have; keep NULL, not a blank.
            "first_air_date": data.get("first_air_date") or None,
            "original_language": data.get("original_language") or "",
            "tmdb_poster_path": data.get("poster_path") or "",
            "tmdb_vote_average": data.get("vote_average"),
            "tmdb_vote_count": data.get("vote_count"),
        },
    )
    return show


def _upsert_seasons(show, seasons):
    for entry in seasons:
        number = entry.get("season_number")
        if number is None:
            continue
        TvSeason.objects.update_or_create(
            show=show,
            season_number=number,
            defaults={
                "name": entry.get("name") or "",
                "overview": entry.get("overview") or "",
                "air_date": entry.get("air_date") or None,
                "tmdb_poster_path": entry.get("poster_path") or "",
                "episode_count": entry.get("episode_count") or 0,
            },
        )


def _upsert_season(show, season_number, data):
    defaults = {
        "name": data.get("name") or "",
        "overview": data.get("overview") or "",
        "air_date": data.get("air_date") or None,
        "tmdb_poster_path": data.get("poster_path") or "",
    }
    # The detail response is authoritative for the count when it carries the list;
    # a summary count that lagged behind an airing season is corrected here.
    episodes = data.get("episodes") or []
    if episodes:
        defaults["episode_count"] = len(episodes)
    season, _ = TvSeason.objects.update_or_create(
        show=show, season_number=season_number, defaults=defaults
    )
    return season


def _upsert_episodes(season, episodes):
    for entry in episodes:
        number = entry.get("episode_number")
        if number is None:
            continue
        # Anchored on its place in the season: that is the identity our catalogue
        # owns, and the TMDB episode id rides along as the canonical external
        # anchor without being what a re-ingest keys on. Each row is its own
        # transaction so that TMDB moving an episode id between two slots between
        # ingests — a unique-anchor collision — skips that row and reconciles on
        # the next pass, rather than failing the page the list is read for.
        try:
            with transaction.atomic():
                TvEpisode.objects.update_or_create(
                    season=season,
                    episode_number=number,
                    defaults={
                        "tmdb_episode_id": entry.get("id") or None,
                        "name": entry.get("name") or "",
                        "overview": entry.get("overview") or "",
                        "air_date": entry.get("air_date") or None,
                        "tmdb_still_path": entry.get("still_path") or "",
                    },
                )
        except IntegrityError:
            continue


def _remember_show_ids(show, external_ids):
    for provider, key in (("imdb", "imdb_id"), ("tvdb", "tvdb_id")):
        value = external_ids.get(key)
        if value:
            remember_external_id(show, provider, value)


# --- Tracking writes --------------------------------------------------------


def set_shelf(user, subject, state):
    """Set ``user``'s manual shelf state for ``subject``.

    State only, and never touched by anything else: logging a viewing does not
    move a shelf a member set by hand. Progress is derived from viewings for
    display; the shelf is theirs to advance.
    """
    field = subject_field(subject)
    shelf, _ = TvShelf.objects.update_or_create(
        user=user, defaults={"state": state}, **{field: subject}
    )
    return shelf


def clear_shelf(user, subject):
    """Remove ``user``'s shelf entry for ``subject`` if there is one."""
    field = subject_field(subject)
    TvShelf.objects.filter(user=user, **{field: subject}).delete()


def quick_watch(user, subject):
    """Log a viewing of ``subject`` dated now, unless the member has one already.

    The fast path for ticking off an episode. Like the movie page's one-tap mark,
    it does not stack a second row on a subject already logged — the log form is
    where a rewatch or an edit goes.
    """
    field = subject_field(subject)
    entry = (
        TvWatch.objects.filter(user=user, **{field: subject})
        .order_by("-watched_date", "-pk")
        .first()
    )
    if entry is None:
        entry = TvWatch.objects.create(
            user=user, watched_date=timezone.now(), **{field: subject}
        )
    return entry
