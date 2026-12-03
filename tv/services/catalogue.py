"""Catalogue ingestion from TMDB: one call per show, one more per season, never a whole series."""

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
from moviebuff.sensitive import categories_in
from movies.releases import tmdb_providers

from ..models import TvEpisode, TvSeason, TvShow
from .external_ids import remember_external_id

# A show read within this window is served from the database, as the movie page does.
CATALOGUE_TTL = datetime.timedelta(hours=24)

# Sections that ride along with the show to keep a page at one call: ids, the keywords (TMDB's only
# anime marker), where a subscription carries it, translations, and every season's credits.
SHOW_SECTIONS = "external_ids,keywords,watch/providers,translations,aggregate_credits"

# A season's credits come with its episodes in the same answer.
SEASON_SECTIONS = "aggregate_credits"
CREDITS_ASKED_KEY = "tv:season-credits-asked:{season_id}"
CREDITS_ASKED_TTL = 24 * 60 * 60
# A season read this recently is not read again on opening, whatever it looks like: one with no
# episodes, or no answer in a language, would cost a call per visit.
SEASON_READ_KEY = "tv:season-read:{season_id}"
SEASON_REREAD_AFTER = 60 * 60

# Sent once a series or a season is read, with the row and TMDB's ``payload``: for apps this one
# cannot import without a cycle.
show_read = Signal()
season_read = Signal()

# How many seasons one series may cost a calendar refresh: one coming, at most one just gone.
CALENDAR_SEASONS = 2

# TMDB has no type for Japanese animation, only this keyword.
ANIME_KEYWORD_ID = 210024


def ensure_show(tmdb_id, *, connector=None):
    """Return the canonical :class:`TvShow` for ``tmdb_id``, fetching if needed.

    One TMDB call, never one per season. ``None`` only when unknown here and TMDB is unreachable.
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

    ``opened`` is for a page being drawn: a read within the hour is not repeated.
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

    For a calendar, whose subject is a date that moved. ``None`` when TMDB is unreachable.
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


# TMDB's made-up name for an untitled episode ("Épisode 5"): shown only when the stored one is made
# up too.
_MADE_UP_NAME = re.compile(r"\w+ \d+")


def _season_translations(show, season_number, data, connector):
    """Read the season again in each other language the site speaks.

    One call per language, not per episode. A language TMDB did not answer for keeps what is stored.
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

    A show refresh writes no episodes, so a new episode or a slipped date is missed otherwise.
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

    The season of the next episode and of the last aired, else the latest. Never specials.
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

    Episodes ingest lazily: a season with fewer rows than TMDB's count is fetched again.
    """
    # A season held since before translations were kept, or one TMDB would not answer in a language
    # for, is re-read.
    if season.translations is None:
        return False
    catalogued = season.episodes.count()
    if catalogued == 0:
        return False
    if season.episode_count and catalogued < season.episode_count:
        return False
    # Credits missing: re-read at most once a day, as a season TMDB does not serve never gets them.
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
    """Return the episode numbers TMDB holds for a season, none if it has no such season.

    Only TMDB's own 404 reads as no season; anything else raises :class:`TmdbUnreachable`.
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

    Only that name: other groups ("DVD Seasons") cut seasons elsewhere. Raises on an unread group.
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
    # A series held since before translations were kept fills them in when next opened.
    return (
        not show.title
        or show.translations is None
        or timezone.now() - show.updated_at > CATALOGUE_TTL
    )


def ingesting_connector():
    """Return a connector for filing a peer's entry, where no answer is not "no".

    Its reads raise :class:`~connectors.tmdb_connector.TmdbUnavailable` except on TMDB's 404.
    """
    return TMDbConnector(api_key=settings.TMDB_API_KEY, raises_unavailable=True)


def _fetch(call, connector):
    """Run one TMDB read, returning ``None`` rather than failing the request."""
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
        "episode_runtime": _episode_runtime(data),
        "original_language": data.get("original_language") or "",
        "production_countries": tmdb_countries(data.get("production_countries")),
        "networks": tmdb_names(data.get("networks")),
        "genres": tmdb_names(data.get("genres")),
        "tmdb_poster_path": data.get("poster_path") or "",
        "tmdb_vote_average": data.get("vote_average"),
        "tmdb_vote_count": data.get("vote_count"),
        "watch_providers": tmdb_providers(data, served_countries()),
    }
    # Only a payload that carried the keywords may speak for them: no section must not un-anime a
    # show.
    keywords = data.get("keywords")
    if keywords is not None:
        defaults["is_anime"] = _is_anime(keywords)
    kinds = categories_in(data)
    if kinds is not None:
        defaults["sensitive_categories"] = kinds
    # Asked for with the show; stored as {} rather than null so it is not asked again each visit.
    translations = translations_from(data)
    defaults["translations"] = translations if translations is not None else {}
    show, _ = TvShow.objects.update_or_create(tmdb_id=tmdb_id, defaults=defaults)
    # TMDB dates are strings and update_or_create returns what it was given: reload so this request
    # renders them like later ones.
    show.refresh_from_db()
    return show


def _episode_runtime(data):
    """How long one episode runs: the first positive length the show lists, else its next or last
    episode's (a finale often runs long), since TMDB has left most shows' list empty.
    """
    lengths = [
        *(data.get("episode_run_time") or []),
        (data.get("next_episode_to_air") or {}).get("runtime"),
        (data.get("last_episode_to_air") or {}).get("runtime"),
    ]
    return next((minutes for minutes in lengths if isinstance(minutes, int) and minutes > 0), None)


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
    # The detail response is authoritative for the count: a summary count may lag an airing season.
    episodes = data.get("episodes") or []
    if episodes:
        defaults["episode_count"] = len(episodes)
    if translations is not None:
        defaults["translations"] = translations
    season, _ = TvSeason.objects.update_or_create(
        show=show, season_number=season_number, defaults=defaults
    )
    # Reloaded as for a show: TMDB dates are strings.
    season.refresh_from_db()
    return season


def _upsert_episodes(season, episodes, translations=None):
    for entry in episodes:
        number = entry.get("episode_number")
        if number is None:
            continue
        # Anchored on its place in the season. One transaction per row: an episode id moved between
        # slots collides, skips, and reconciles next pass.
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
    # Read off the show's own TMDB record: outranks a peer's claim for the same id.
    for provider, key in (("imdb", "imdb_id"), ("tvdb", "tvdb_id")):
        value = external_ids.get(key)
        if value:
            remember_external_id(show, provider, value, source=SOURCE_TMDB)
