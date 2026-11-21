"""Catalogue ingestion from TMDB.

Ingestion is bounded on purpose. A show page reads the show and its season list
in one TMDB call; a season page reads that season's episodes in one more. Nothing
walks a whole series in a request — the per-episode external-id enrichment the
design leans on for the scrobble bridge is a Phase 3 Celery job, not this.
"""

from __future__ import annotations

import datetime
import re

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.dispatch import Signal
from django.utils import timezone

from connectors.tmdb_connector import TMDbConnector
from moviebuff.catalogue_language import spoken, translations_from
from moviebuff.catalogues import SOURCE_TMDB
from moviebuff.countries import served_countries
from moviebuff.facts import tmdb_countries, tmdb_names
from movies.releases import tmdb_providers

from ..models import TvEpisode, TvSeason, TvShow
from .external_ids import remember_external_id

# A show already read from TMDB within this window is served from the database
# rather than fetched again, the way the movie page treats its own freshness.
CATALOGUE_TTL = datetime.timedelta(hours=24)

# All of them ride along with the show itself, so the page still costs one call:
# its ids, the keywords that are the only place TMDB admits to anime, and where
# a subscription carries it.
# The translations ride along too, so a page can show the series' title and
# summary in the reader's language (moviebuff.catalogue_language), and so do the
# credits of every season together, which the people app keeps (:data:`show_read`).
SHOW_SECTIONS = "external_ids,keywords,watch/providers,translations,aggregate_credits"

# A season's credits come with its episodes, each of which carries its own crew
# and guests in the same answer.
SEASON_SECTIONS = "aggregate_credits"
CREDITS_ASKED_KEY = "tv:season-credits-asked:{season_id}"
CREDITS_ASKED_TTL = 24 * 60 * 60
# A season read this recently on being opened is not read again on being opened,
# whatever it looks like: one TMDB lists no episodes for, or that a language
# never answers for, would otherwise cost a call at every visit to it or to its
# episodes.
SEASON_READ_KEY = "tv:season-read:{season_id}"
SEASON_REREAD_AFTER = 60 * 60

# Sent once a series or a season has been read from TMDB, with the row and the
# ``payload`` as TMDB answered it: what another app keeps of that answer, it
# keeps from here. For the apps this one cannot import without importing itself
# back.
show_read = Signal()
season_read = Signal()

# How many seasons one series may cost a calendar refresh. A show has one season
# coming and at most one just gone; opening more is paying for a history the
# shelves already know.
CALENDAR_SEASONS = 2

# TMDB has no type for animation out of Japan, only this keyword, which is what
# every tool that tells anime apart from cartoons ends up reading.
ANIME_KEYWORD_ID = 210024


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
    data = _fetch(lambda c: c.get_tv_details(tmdb_id, append=SHOW_SECTIONS), connector)
    if data is None:
        return show
    return _file_show(tmdb_id, data)


def ensure_season(show, season_number, *, connector=None, opened=False):
    """Return ``show``'s season, fetching its episodes the first time it is asked.

    The season row itself may already exist from the show's summary; its episodes
    are read only when the season is opened, in one TMDB call. Returns ``None``
    when the season is unknown and TMDB cannot be reached.

    ``opened`` is for a page being drawn: one read on being opened within the
    hour is not read again however it looks (see :data:`SEASON_READ_KEY`). A
    media server's hook or an import placing an episode still reads at once.
    """
    season = TvSeason.objects.filter(show=show, season_number=season_number).first()
    read_lately = SEASON_READ_KEY.format(season_id=getattr(season, "pk", None))
    if season is not None and opened and cache.get(read_lately) is not None:
        return season
    if season is not None and _season_is_current(season):
        return season
    read = refresh_season_episodes(show, season_number, connector=connector)
    if read is not None and opened:
        cache.set(SEASON_READ_KEY.format(season_id=read.pk), True, SEASON_REREAD_AFTER)
    return read or season


def refresh_season_episodes(show, season_number, *, connector=None):
    """Read a season's episodes again, however complete it already looks.

    :func:`ensure_season` stops asking once the rows it holds reach the count
    TMDB gave — right for a page somebody opened, and wrong for a calendar,
    whose whole subject is an announced date that has since moved. Returns
    ``None`` when TMDB cannot be reached, so a caller keeps what it had.
    """
    data = _fetch(
        lambda c: c.get_tv_season_details(show.tmdb_id, season_number, append=SEASON_SECTIONS),
        connector,
    )
    if data is None:
        return None
    translated = _season_translations(show, season_number, data, connector)
    season = _upsert_season(show, season_number, data, translated["season"])
    _upsert_episodes(season, data.get("episodes") or [], translated["episodes"])
    season_read.send(sender=TvSeason, season=season, payload=data)
    if not season.credits_read:
        TvSeason.objects.filter(pk=season.pk).update(credits_read=True)
        season.credits_read = True
    return season


# A name TMDB makes up for an episode it has no title for in that language:
# "Épisode 5". Shown only when the stored one is made up too, or a French
# reader of Severance would read "Épisode 1" for "Good News About Hell".
_MADE_UP_NAME = re.compile(r"\w+ \d+")


def _season_translations(show, season_number, data, connector):
    """Read the season again in each other language the site speaks.

    One call per language brings the season and every episode in it, where
    TMDB's own translations would take one call per episode. The stored text is
    TMDB's English, so English is not asked twice. A language TMDB did not answer
    for says nothing about what it holds, so what is stored in it stays, and a
    season holding nothing yet stays at ``None``, which has it read again when opened.
    """
    season: dict = {}
    episodes: dict = {}
    unread: list[str] = []
    for language in spoken():
        if language == "en":
            continue
        localized = _fetch(
            lambda c, lang=language: c.get_tv_season_details(
                show.tmdb_id, season_number, language=lang
            ),
            connector,
        )
        if not isinstance(localized, dict):
            unread.append(language)
            continue
        words = _words(localized, data)
        if words:
            season[language] = words
        stored = {
            entry.get("episode_number"): entry
            for entry in data.get("episodes") or []
            if isinstance(entry, dict)
        }
        for entry in localized.get("episodes") or []:
            if not isinstance(entry, dict):
                continue
            number = entry.get("episode_number")
            words = _words(entry, stored.get(number) or {})
            if number is not None and words:
                episodes.setdefault(number, {})[language] = words
    if unread:
        season, episodes = _keeping_unread(show, season_number, data, season, episodes, unread)
    return {"season": season, "episodes": episodes}


def _keeping_unread(show, season_number, data, season, episodes, unread):
    """Lay what was read over what is stored, for the languages that went unread."""

    def merged(stored, read):
        if stored is None:
            return None
        return {**read, **{language: stored[language] for language in unread if language in stored}}

    held = TvSeason.objects.filter(show=show, season_number=season_number).first()
    held_episodes = dict(
        TvEpisode.objects.filter(season=held).values_list("episode_number", "translations")
    )
    numbers = [entry.get("episode_number") for entry in data.get("episodes") or []]
    return (
        merged(held.translations if held else None, season),
        {number: merged(held_episodes.get(number), episodes.get(number, {})) for number in numbers},
    )


def _words(localized, stored) -> dict:
    """Keep what a translation says that is worth showing over the stored text."""
    words = {}
    name = _text(localized.get("name"))
    made_up = _MADE_UP_NAME.fullmatch(name) and not _MADE_UP_NAME.fullmatch(
        _text(stored.get("name"))
    )
    if name and not made_up:
        words["title"] = name
    overview = _text(localized.get("overview"))
    if overview:
        words["overview"] = overview
    return words


def _text(value) -> str:
    """Return a field TMDB sent as text, or nothing for whatever else it sent."""
    return value.strip() if isinstance(value, str) else ""


def refresh_show_calendar(show, *, connector=None, today=None):
    """Bring a series' announced episodes up to date, stale or not.

    A show's own refresh writes season summaries and no episodes at all, and the
    seasons it does hold are never read again once they look complete. So the
    two things a calendar needs — a new episode of a season already catalogued,
    and a date that slipped — are exactly the two nothing here would fetch.

    One call for the series, then at most :data:`CALENDAR_SEASONS` for the
    seasons that can still hold a date. Returns how many seasons were read.
    """
    connector = connector or TMDbConnector(api_key=settings.TMDB_API_KEY)
    data = _fetch(lambda c: c.get_tv_details(show.tmdb_id, append=SHOW_SECTIONS), connector)
    if data is None:
        return 0
    show = _file_show(show.tmdb_id, data)
    read = 0
    for season_number in _calendar_seasons(data, today or timezone.localdate()):
        if refresh_season_episodes(show, season_number, connector=connector) is not None:
            read += 1
    return read


def _calendar_seasons(data, today):
    """Which seasons of a series can still hold a date worth re-reading.

    TMDB names them itself, either side of now: the season the next episode is
    in, and the one the last aired episode was in. Short of both — a series
    between seasons, or one TMDB has only announced — the latest season it lists
    is the only one anything is still expected from. Specials are never read for
    a calendar: season 0 collects everything a series ever put out beside its
    run, and its dates are years old.
    """
    numbers = []
    for key in ("next_episode_to_air", "last_episode_to_air"):
        number = (data.get(key) or {}).get("season_number")
        if number:
            numbers.append(number)
    if not numbers:
        upcoming = [
            season.get("season_number")
            for season in data.get("seasons") or []
            if season.get("season_number")
        ]
        latest = [
            season.get("season_number")
            for season in data.get("seasons") or []
            if season.get("season_number") and _airs_from(season) >= today
        ]
        numbers = latest or upcoming[-1:]
    kept = []
    for number in numbers:
        if number not in kept:
            kept.append(number)
    return kept[:CALENDAR_SEASONS]


def _airs_from(season):
    """The day a season starts, or the far past when TMDB has not said."""
    try:
        return datetime.date.fromisoformat((season.get("air_date") or "")[:10])
    except (TypeError, ValueError):
        return datetime.date.min


def _season_is_current(season):
    """Say whether every episode TMDB gives the season is already catalogued.

    Episodes ingest lazily, so a season with none yet is fetched, and one holding
    fewer rows than TMDB says it has is fetched again — which is how a still-airing
    show picks up newly aired episodes once a show refresh has bumped the count.
    """
    # A season held since before translations were kept, or read while TMDB
    # would not answer in a language, is read again, episodes and all, the next
    # time it is opened.
    if season.translations is None:
        return False
    catalogued = season.episodes.count()
    if catalogued == 0:
        return False
    if season.episode_count and catalogued < season.episode_count:
        return False
    # One held since before credits were kept is read again for them, but at most
    # once a day: a season TMDB no longer serves never gets them, and would
    # otherwise cost a call at every visit to it or to any of its episodes.
    return season.credits_read or not cache.add(
        CREDITS_ASKED_KEY.format(season_id=season.pk), True, CREDITS_ASKED_TTL
    )


def ensure_episode(show, season_number, episode_number, *, connector=None):
    """Return one canonical episode, ingesting its season if that is what it takes."""
    season = ensure_season(show, season_number, connector=connector)
    if season is None:
        return None
    return season.episodes.filter(episode_number=episode_number).first()


class TmdbUnreachable(Exception):
    """TMDB gave no answer, which says nothing about what it holds."""


def episode_numbers_on_tmdb(
    *, show: TvShow, season_number: int, connector: TMDbConnector | None = None
) -> set[int]:
    """Return the episode numbers TMDB holds for a season, and none if it has no such season.

    For a caller whose next step depends on the answer being a real one: a season
    TMDB did not manage to serve is not a season it does not have, so only its own
    404 reads as that, and anything else raises :class:`TmdbUnreachable`.
    """
    connector = connector or TMDbConnector(api_key=settings.TMDB_API_KEY)
    try:
        data = connector.get_tv_season_details(show.tmdb_id, season_number)
    except (requests.RequestException, ValueError) as error:
        if _not_found(error):
            return set()
        raise TmdbUnreachable from error
    return {episode.get("episode_number") for episode in data.get("episodes") or []}


def seasons_groups(*, show: TvShow, connector: TMDbConnector | None = None) -> list[dict]:
    """Return the episode groups TMDB's editors named "Seasons" for ``show``.

    Only that name, and that is what stops a "DVD Seasons" or an "Original" order
    from being read as what a member's media server means by a season: those carry
    parts called "Season 3" too, cut somewhere else. Raises :class:`TmdbUnreachable`
    when one of them could not be read, since it might have been the one to disagree.
    """
    connector = connector or TMDbConnector(api_key=settings.TMDB_API_KEY)
    try:
        return [
            connector.get_tv_episode_group(group.get("id"))
            for group in connector.get_tv_episode_groups(show.tmdb_id)
            if (group.get("name") or "").strip().casefold() == "seasons"
        ]
    except (requests.RequestException, ValueError) as error:
        if _not_found(error):
            return []
        raise TmdbUnreachable from error


def _not_found(error) -> bool:
    return isinstance(error, requests.HTTPError) and (
        error.response is not None and error.response.status_code == 404
    )


def _show_is_stale(show):
    # A series held since before translations were kept fills them in the next
    # time it is opened, with nothing to run by hand.
    return (
        not show.title
        or show.translations is None
        or timezone.now() - show.updated_at > CATALOGUE_TTL
    )


def ingesting_connector():
    """Return a connector for filing a peer's entry, where no answer is not "no".

    Its reads raise :class:`~connectors.tmdb_connector.TmdbUnavailable`, which
    :func:`_fetch` lets through, on everything but TMDB's 404, which stays what it
    is to any other caller: nothing there.
    """
    return TMDbConnector(api_key=settings.TMDB_API_KEY, raises_unavailable=True)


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


def _file_show(tmdb_id, data):
    """Write one TMDB answer about a series: the show, its seasons, its ids."""
    show = _upsert_show(tmdb_id, data)
    _upsert_seasons(show, data.get("seasons") or [])
    _remember_show_ids(show, data.get("external_ids") or {})
    show_read.send(sender=TvShow, show=show, payload=data)
    return show


def _upsert_show(tmdb_id, data):
    defaults = {
        "title": data.get("name") or "",
        "original_title": data.get("original_name") or "",
        "overview": data.get("overview") or "",
        # TMDB sends "" for a date it does not have; keep NULL, not a blank.
        "first_air_date": data.get("first_air_date") or None,
        "next_air_date": (data.get("next_episode_to_air") or {}).get("air_date") or None,
        "status": data.get("status") or "",
        "episode_runtime": _episode_runtime(data.get("episode_run_time")),
        "original_language": data.get("original_language") or "",
        "production_countries": tmdb_countries(data.get("production_countries")),
        "networks": tmdb_names(data.get("networks")),
        "genres": tmdb_names(data.get("genres")),
        "tmdb_poster_path": data.get("poster_path") or "",
        "tmdb_vote_average": data.get("vote_average"),
        "tmdb_vote_count": data.get("vote_count"),
        "watch_providers": tmdb_providers(data, served_countries()),
    }
    # Only a payload that actually carried the keywords may speak for them: a
    # call made without that section must not quietly un-anime a show.
    keywords = data.get("keywords")
    if keywords is not None:
        defaults["is_anime"] = _is_anime(keywords)
    # Asked for with the show (SHOW_SECTIONS); an answer without them has none
    # to give, stored as {} rather than null so it is not asked again each visit.
    translations = translations_from(data)
    defaults["translations"] = translations if translations is not None else {}
    show, _ = TvShow.objects.update_or_create(tmdb_id=tmdb_id, defaults=defaults)
    # TMDB sends its dates as strings, and update_or_create hands back the row
    # holding exactly what it was given. Reload so the request that ingests a
    # show renders its dates like every later one, instead of dropping them.
    show.refresh_from_db()
    return show


def _episode_runtime(runtimes):
    """How long one episode runs, out of the several lengths a show may list.

    TMDB gives a list because a show can run to more than one length; the first
    positive one is the one that describes an ordinary episode.
    """
    for minutes in runtimes or []:
        if minutes:
            return minutes
    return None


def _is_anime(keywords):
    return any(entry.get("id") == ANIME_KEYWORD_ID for entry in keywords.get("results") or [])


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


def _upsert_season(show, season_number, data, translations=None):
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
    if translations is not None:
        defaults["translations"] = translations
    season, _ = TvSeason.objects.update_or_create(
        show=show, season_number=season_number, defaults=defaults
    )
    # Reloaded for the same reason a show is: TMDB writes its dates as strings,
    # and the row comes back holding what it was handed.
    season.refresh_from_db()
    return season


def _upsert_episodes(season, episodes, translations=None):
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
                        **(
                            {"translations": translations.get(entry["episode_number"], {})}
                            if translations is not None
                            else {}
                        ),
                    },
                )
        except IntegrityError:
            continue


def _remember_show_ids(show, external_ids):
    # Read off the show's own TMDB record, so these outrank anything a peer says
    # about the same id and are put right by the next refresh if TMDB moves.
    for provider, key in (("imdb", "imdb_id"), ("tvdb", "tvdb_id")):
        value = external_ids.get(key)
        if value:
            remember_external_id(show, provider, value, source=SOURCE_TMDB)
