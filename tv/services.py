"""Writes over the TV catalogue: ingest it from TMDB, converge its identity, and
record what a member shelves and logs.

Ingestion is bounded on purpose. A show page reads the show and its season list
in one TMDB call; a season page reads that season's episodes in one more. Nothing
walks a whole series in a request — the per-episode external-id enrichment the
design leans on for the scrobble bridge is a Phase 3 Celery job, not this.
"""

from __future__ import annotations

import datetime
import re
from functools import reduce

import requests
from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Q
from django.dispatch import Signal
from django.utils import timezone

from connections import browse
from connectors.tmdb_connector import TMDbConnector
from fedi.audience import Visibility, narrower, widest
from fedi.services.notes import withdraw_note
from fedi.services.pieces import WIRE_COMPLETE
from moviebuff.catalogue_language import spoken, translations_from
from moviebuff.catalogues import SOURCE_PEER, SOURCE_TMDB, outranks
from moviebuff.countries import served_countries
from moviebuff.facts import tmdb_countries, tmdb_names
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
from moviebuff.shelf_rows import (
    CORRECTION_WINDOW,  # noqa: F401  — re-exported: tv.services is where callers look
    asks_before_retracting,  # noqa: F401
    retract,
    stated_at,  # noqa: F401
    within_correction_window,
)
from moviebuff.viewing_dates import NEWEST_FIRST, Precision
from moviebuff.viewings import SOURCE_MANUAL
from moviebuff.visibility import default_for, sayable_in
from moviebuff.where_to_watch import where_to_watch
from movies.releases import tmdb_providers

from .models import (
    CANONICAL_PROVIDERS,
    TvEpisode,
    TvExternalId,
    TvProgress,
    TvSeason,
    TvShow,
    TvWatch,
    TvWatchlist,
    TvWatchSession,
    container_field,
    subject_field,
)
from .selectors import logged_watch, progress_includes_specials, progress_state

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


def remember_external_id(subject, provider, value, *, source=SOURCE_PEER):
    """Record that ``provider``/``value`` names ``subject``, idempotently.

    The convergence :func:`~fedi.services.movies.remember_alias` does for movies:
    an id seen once is filed against the subject it named, so it resolves next
    time without asking.

    An id names one thing, so the pairing is exclusive and a disagreement has to
    be settled rather than averaged. ``source`` says where this one came from, and
    the better-placed source wins — see :func:`moviebuff.catalogues.outranks`.
    Equal standing leaves what is recorded alone. A repointed id merges nothing:
    a source wrong about which subject an id names has shown itself wrong, not
    shown the two subjects to be one.

    The canonical anchors are refused here: they belong on the row's own unique
    column, never on the secondary table, and the resolver reads them only there.
    """
    if not provider or value in (None, ""):
        return None
    if provider in CANONICAL_PROVIDERS:
        raise ValueError(f"{provider!r} is a canonical anchor, not a secondary id")
    value = str(value)
    if _contradicts_a_better_source(subject, provider, value, source):
        return None
    external = TvExternalId.objects.filter(provider=provider, value=value).first()
    if external is not None:
        return _settle_external_id(external, subject, source)
    try:
        with transaction.atomic():
            return TvExternalId.objects.create(
                provider=provider,
                value=value,
                source=source,
                **{subject_field(subject): subject},
            )
    except IntegrityError:
        # Another writer filed the same id between the read and the insert. The
        # savepoint is what leaves the surrounding transaction usable.
        external = TvExternalId.objects.filter(provider=provider, value=value).first()
        if external is None:
            raise
        return _settle_external_id(external, subject, source)


def _contradicts_a_better_source(subject, provider, value, source):
    """Say whether this subject is already given a different id there, on better word.

    The movie side's rule — see :func:`movies.services._contradicts_a_better_source`
    — read at the level the claim is about. A season may carry a MyAnimeList
    number while its series carries another, which is the normal shape of an
    anime, so the two never contradict each other.
    """
    held = (
        TvExternalId.objects.filter(provider=provider, **{subject_field(subject): subject})
        .exclude(value=value)
        .first()
    )
    return held is not None and outranks(held.source, source)


def _settle_external_id(external, subject, source):
    """Apply the precedence rule to an id already paired with a subject."""
    field = subject_field(subject)
    if external.level == field and getattr(external, f"{field}_id") == subject.pk:
        # The same pairing said again. Hold it on the better source, so the next
        # writer to disagree has more to beat.
        if outranks(source, external.source):
            external.source = source
            external.save(update_fields=["source"])
        return external
    if not outranks(source, external.source):
        return external
    # Exactly one of the three may be set, so the other two go as this one lands.
    for level in ("show", "season", "episode"):
        setattr(external, f"{level}_id", subject.pk if level == field else None)
    external.source = source
    external.save(update_fields=["show", "season", "episode", "source"])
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


# --- Tracking writes --------------------------------------------------------


def set_watchlist(user, subject):
    """Put a show or a season on ``user``'s watchlist — the intention axis.

    Idempotent, and independent of how far they have got: a series watched to the
    end can be set aside again to be rewatched, which is exactly what one column
    holding both could never say. An episode is refused by
    :func:`~tv.models.container_field` — one sets a series aside, not an S3E7.
    """
    field = container_field(subject)
    entry = TvWatchlist.objects.live().filter(user=user, **{field: subject}).first()
    if entry is None:
        # Putting it back after taking it off is a second gesture, so it is a
        # second row: the first one stays where it is, marked and dated, because
        # it is what the member's history and everybody's timeline still show.
        entry = TvWatchlist.objects.create(
            user=user, visibility=default_for(user), **{field: subject}
        )
    return entry


def clear_watchlist(user, subject, *, forget=False):
    """Take a show or a season off ``user``'s watchlist.

    Two ways off, and the difference is whether anything was really said. A slip
    caught inside the correction window takes its note down with it. Past that,
    changing one's mind is not a reason to reach into everybody else's server and
    unsay something that was true when it was said — so the row is marked, kept,
    and goes on being the member's history. ``forget`` is the member asking for
    the note to go anyway, which is theirs to ask.
    """
    field = container_field(subject)
    for entry in TvWatchlist.objects.live().filter(user=user, **{field: subject}):
        retract(entry, forget=forget)


def set_progress(user, subject, state, *, visibility=None):
    """Set ``user``'s standing on a show or a season by hand — the fact axis.

    What a member types, as opposed to what :func:`recompute_progress` counts.
    It is recorded as theirs, so unticking the last episode under it later does
    not sweep away a sentence nobody derived. An episode has no standing: it is
    seen or it is not, and the viewing says so.
    """
    field = container_field(subject)
    entry = TvProgress.objects.live().filter(user=user, **{field: subject}).first()
    if entry is None:
        entry = TvProgress(user=user, **{field: subject})
    if entry.pk is None or entry.derived:
        # A count was only as visible as the ticks under it. The member's own
        # word is theirs to address: what they chose, or their default.
        entry.visibility = visibility or default_for(user)
    entry.state = state
    entry.derived = False
    entry.save()
    return entry


def clear_progress(user, subject, *, forget=False):
    """Take back the standing ``user`` typed, leaving what their ticks still say.

    Clearing takes down the sentence and the note that published it, and then the
    count is asked again — because the episodes ticked underneath are still ticked,
    and a card that answered "not started" over a bar reading two of four was
    contradicting itself in the space of one line. That is what ``derived`` is for:
    what is left after a member unsays their own words is whatever their viewings
    say without them.
    """
    field = container_field(subject)
    for entry in TvProgress.objects.live().filter(user=user, **{field: subject}):
        # A counted standing is nobody's gesture — the viewings underneath are the
        # statement — so it has no history to leave behind and simply goes.
        retract(entry, forget=forget or entry.derived)
    recompute_progress(user, subject)


# --- Where a member stands, counted from the episodes underneath -------------


def recompute_progress(user, subject) -> None:
    """Work the standing out again for every container ``subject`` sits in.

    The roll-up. Ticking an episode is a fact about its season and about its
    series too, and reading that back by counting episodes on every shelf page
    would cost a query per series; so it is counted once, here, after each write
    that moves an episode, and stored.

    It runs upwards only. A season is answered by its own episodes and a show by
    its seasons', so there is nothing below an episode to ask and nothing above a
    show to tell — the carry *down* is a separate thing, done by whoever ticks the
    episodes (:func:`set_watched`, :func:`quick_watch`).
    """
    for container in _containers_of(subject):
        _store_derived_progress(user, container)


def _containers_of(subject):
    """Return the containers a subject's standing is a fact about, innermost first.

    A series answers for its seasons as well as for itself. Asked about a show
    alone, this used to return the show alone — so unmarking a series left every
    one of its seasons standing on "watched" with nothing ticked underneath, and
    the series came straight back onto the shelf it had just been taken off,
    because a shelf reads a season's standing as its series'.
    """
    if isinstance(subject, TvEpisode):
        return [subject.season, subject.season.show]
    if isinstance(subject, TvSeason):
        return [subject, subject.show]
    if isinstance(subject, TvShow):
        return [*TvSeason.objects.filter(show=subject), subject]
    return []


def recount_around_what_was_typed(user, subject) -> None:
    """Recount for a write that only fills in, leaving every standing the member typed.

    A count is not them saying so: it has just been overtaken by these ticks, and two
    rows of one import landing on one season would otherwise stop at what the first
    ticked. Per container, because a recount writes all of them, and a recount may
    otherwise raise a typed "watching" (see :func:`_may_replace`).
    """
    for container in _containers_of(subject):
        if not _already_tracked(user, container, derived=False):
            _store_derived_progress(user, container)


def _take_back_giving_up(user, subject) -> None:
    """Clear a hand-set "dropped" above a subject somebody has just watched.

    Watching an episode of a series marked dropped says plainly enough that it
    was not dropped after all. Said on the *adding* side on purpose: a recount
    runs when a viewing is removed too, and doing it there put a series back on
    "watching" the moment somebody tidied up a single tick under one they had
    deliberately given up on.
    """
    for container in _containers_of(subject):
        TvProgress.objects.live().filter(
            user=user,
            derived=False,
            state=TvProgress.DROPPED,
            **{container_field(container): container},
        ).delete()


def _store_derived_progress(user, container) -> None:
    """Write what the episodes say about ``container``, or take back what they said."""
    state = _counted_state(user, container)
    field = container_field(container)
    entry = TvProgress.objects.live().filter(user=user, **{field: container}).first()
    if state is None:
        # Nothing under it is ticked any more. A standing a count put there has
        # nothing left to stand on and goes; one the member typed is a sentence
        # only they may take back, so it stays exactly where they left it.
        if entry is not None and entry.derived:
            entry.delete()
        return
    visibility = _seen_visibility(user, container, state)
    if entry is not None and entry.state == state:
        # Already saying the right thing. Left untouched rather than rewritten,
        # so a member who declared a series watched keeps the declaration as
        # theirs even when the count agrees with it — and unticking an episode
        # later takes back a count, never their word. A count is still as
        # visible as the ticks it rests on, which may have moved.
        if entry.derived and entry.visibility != visibility:
            entry.visibility = visibility
            entry.save(update_fields=["visibility", "updated_at"])
        return
    if entry is not None and not entry.derived and not _may_replace(entry.state, state):
        return
    if entry is None:
        entry = TvProgress(user=user, **{field: container})
    entry.state = state
    entry.derived = True
    entry.visibility = visibility
    entry.save()


def _may_replace(said, counted) -> bool:
    """Whether a counted standing may take the place of one the member typed.

    A count never lowers a declaration. Somebody who marked a series watched from
    a list that named no episodes has said they finished it; ticking one episode
    afterwards — a rewatch, a gap filled in — records one more episode seen, and
    is no reason to tell them they are one in and counting.

    It may only raise one. Contradicting a member's word is the business of the
    write that contradicts it — see :func:`_take_back_giving_up`, which runs when
    an episode is *added* — and never of a recount, because a recount also runs
    when one is taken away. It ran there too, so deleting a single viewing under a
    series somebody had given up on put it back on "watching", while every peer
    went on reading that they had dropped it.
    """
    return not (
        said == TvProgress.WATCHED and counted == TvProgress.WATCHING or said == TvProgress.DROPPED
    )


def _counted_state(user, container):
    """Return what the episodes under ``container`` say, or ``None`` if they say nothing.

    ``watched`` only once every episode the catalogue *announces* has been seen —
    not merely every episode aired so far. A season still coming out cannot be
    finished, however up to date a member is, and a series with another episode
    dated ahead of it cannot either. Being caught up is
    :func:`~tv.selectors.new_episodes_for`'s business, and it says so without
    claiming the thing is over.
    """
    seen, announced = _seen_and_announced(user, container)
    if not seen:
        return None
    if announced and seen >= announced and not _more_to_come(container):
        return TvProgress.WATCHED
    return TvProgress.WATCHING


def _seasons_counted(user, container):
    """Return the seasons whose episodes say where ``user`` stands on ``container``."""
    if isinstance(container, TvSeason):
        return TvSeason.objects.filter(pk=container.pk)
    seasons = TvSeason.objects.filter(show=container)
    if not progress_includes_specials(user):
        # A member who counts the specials out of a series is not left short
        # of finishing it because one aired.
        seasons = seasons.exclude(season_number=0)
    return seasons


def _seen_visibility(user, container, state) -> str:
    """Return who may read a standing counted from the viewings under ``container``.

    A count says no more than the ticks do, and no less. Anybody who may read one
    of them can work out that the series is under way; only somebody who may read
    every episode can work out that it is finished. So under way is as visible as
    the widest tick, and finished as the narrowest episode — each episode as
    visible as the widest of its own ticks.
    """
    per_episode: dict[int, list[str]] = {}
    for episode_id, visibility in TvWatch.objects.filter(
        user=user, episode__season__in=_seasons_counted(user, container)
    ).values_list("episode_id", "visibility"):
        per_episode.setdefault(episode_id, []).append(visibility)
    each = [widest(seen) for seen in per_episode.values()]
    if state != TvProgress.WATCHED:
        return widest(each)
    return reduce(narrower, each, Visibility.PUBLIC) if each else Visibility.DIRECT


def _seen_and_announced(user, container):
    """Count the episodes ticked under a container, against the number it holds."""
    seasons = _seasons_counted(user, container)
    seen = (
        TvWatch.objects.filter(user=user, episode__season__in=seasons)
        .values("episode")
        .distinct()
        .count()
    )
    announced = sum(
        max(row["episode_count"], row["ingested"])
        for row in seasons.annotate(ingested=Count("episodes")).values("episode_count", "ingested")
    )
    return seen, announced


def _more_to_come(container) -> bool:
    """Whether the catalogue says another episode of this container is still due.

    A season is answered by its own episodes. It used to be answered by the
    series', on the reasoning that a run cannot be over while the show it belongs
    to has another episode dated ahead — but that is the show's business, not the
    season's, and it meant a season entirely aired and entirely seen could never
    read as finished for any series that was coming back. Which is most of them.

    A show is answered by what TMDB dates next for it, because a season it has not
    opened yet holds no episodes to count.
    """
    today = timezone.localdate()
    if isinstance(container, TvSeason):
        return container.episodes.filter(air_date__gt=today).exists()
    # Compared with today, not merely present: a date that has passed is not
    # something still due, and a stale one would otherwise hold a finished series
    # on "watching" until some page view happened to refresh it. The episodes are
    # read too, because a season already opened can hold one dated ahead that the
    # show's own field says nothing about.
    return (container.next_air_date is not None and container.next_air_date > today) or (
        TvEpisode.objects.filter(season__show=container, air_date__gt=today).exists()
    )


def quick_watch(user, subject, *, source=SOURCE_MANUAL, source_ref=""):
    """Log a viewing of ``subject`` dated now, unless the member has one already.

    The fast path for ticking off an episode. Like the movie page's one-tap viewing,
    it does not stack a second row on a subject already logged — the log form is
    where a rewatch or an edit goes.

    Aimed at a season or a series it carries down too, ticking every episode that
    has come out, because saying "I watched this season" while leaving its
    episodes unticked would leave the progress underneath contradicting the
    standing above it. What has not aired is never ticked: an episode still to
    come is not one anybody has seen.

    Where the viewing came from is stamped on whatever this creates, so that a
    media server sending the same event twice — and they all do, whenever a
    delivery looks to them like it failed — lands on the row it already wrote
    instead of beside it. A viewing made here by hand carries no reference at
    all, which is what leaves a rewatch free to repeat. Nothing is stamped on a
    viewing that was already there: that one was somebody's own gesture, and an
    event arriving afterwards does not get to claim it.
    """
    field = subject_field(subject)
    entry = TvWatch.objects.filter(user=user, **{field: subject}).order_by(*NEWEST_FIRST).first()
    if entry is not None:
        return entry
    watched_date = timezone.now()
    if isinstance(subject, TvEpisode):
        # One at a time is a run, and a run raises one note between them all —
        # see :class:`~tv.models.TvWatchSession`.
        with transaction.atomic():
            entry = _tick_in_a_run(
                user, subject, watched_date, source=source, source_ref=source_ref
            )
            settle_watch_session(entry.session, watched_date)
        return entry
    ticked = _tick_episodes(user, released_episodes_under(subject), watched_date, source=source)
    # Settled before the viewing is written, as :func:`set_watched` does: its
    # note reads the standing to say whether the season was finished.
    _take_back_giving_up(user, subject)
    recompute_progress(user, subject)
    entry = TvWatch(
        user=user,
        watched_date=watched_date,
        source=source,
        source_ref=source_ref,
        visibility=default_for(user),
        **{field: subject},
    )
    entry.sweeping = ticked
    entry.save()
    # What it ticked is the viewing's, as a picker's is: narrowing it later
    # takes those episodes with it, and none ticked before it.
    _record_the_sweep(user, entry, ticked)
    carry_completion_up(user, subject)
    return entry


def catch_up(user, episodes, *, watched_date, visibility=None):
    """Tick off what aired since a show or a season was marked watched, as one evening.

    Each episode joins a run the way a tick on the season page does, so the
    evening raises one note naming them, not one each; the runs are settled once
    the last of their episodes is in, rather than rewritten tick by tick. Episodes
    of two seasons are two runs: the first is closed when the second opens, and is
    settled as it stands then, closed.
    """
    current = None
    with transaction.atomic():
        for episode in sorted(episodes, key=lambda e: (e.season.season_number, e.episode_number)):
            if TvWatch.objects.filter(user=user, episode=episode).exists():
                continue
            entry = _tick_in_a_run(user, episode, watched_date, visibility=visibility)
            if current is not None and entry.session_id != current.pk:
                # Opening the new run closed this one in the database, behind the
                # copy held here; settling the copy as it was would reopen it.
                current.refresh_from_db(fields=["closed_at"])
                settle_watch_session(current, watched_date)
            current = entry.session
        if current is not None:
            settle_watch_session(current, watched_date)


def _tick_in_a_run(
    user, episode, when, *, visibility=None, source=SOURCE_MANUAL, source_ref=""
) -> TvWatch:
    """Log one episode inside the run it belongs to, leaving the run to be settled.

    The standing is counted here, before the run is settled, because the note the
    run raises reads it. The caller holds the transaction: the hold
    :func:`open_watch_session` takes on the run lasts as long as it and no longer,
    and ending it before the run is settled would let a second tick in at exactly
    the moment the count is being read.
    """
    session = open_watch_session(user, episode, when, visibility=visibility)
    entry = TvWatch.objects.create(
        user=user,
        episode=episode,
        watched_date=when,
        session=session,
        source=source,
        source_ref=source_ref,
        visibility=session.visibility,
    )
    _take_back_giving_up(user, episode)
    recompute_progress(user, episode)
    carry_completion_up(user, episode)
    return entry


# --- A run of episodes ticked off in one sitting ----------------------------

# How long a run stays open, measured from its last tick rather than its first,
# so an evening is never cut in half however long it goes on. Three hours is
# roughly "the same sitting" and comfortably longer than any episode.
BINGE_WINDOW = datetime.timedelta(hours=3)


def open_watch_session(user, episode, when, *, visibility=None):
    """Return the run this tick belongs to, opening one if the last has closed.

    Scoped to the series: two series watched the same evening are two runs, and
    the note each raises is about its own.

    Four things end a run. The window shutting is one; a tick landing in another
    season is another, which makes it the start of something rather than more of
    the same — see :func:`_left_the_season_behind`; the audience having moved —
    ``visibility``, or the member's default — since a run is one note and a note
    has one audience;
    and its note having been taken down, since a run its author took down has
    nothing more to say — see :func:`taken_down`.

    Two ticks can arrive at once — a media server marking a season played sends an
    event per episode in the same second, and the workers reading them run side by
    side — so finding the run and opening one are not two moments a member's
    evening can be split across. The row is held while this decides, and where a
    hold is not enough because there is no row yet, the constraint on open runs is
    what settles which of the two writers opened the evening; the other joins it
    rather than publishing a second post about the same sitting.
    """
    series = episode.season.show
    audience = visibility or default_for(user)
    with transaction.atomic():
        session = _open_run(user, series)
        if session is not None:
            if (
                session.last_tick_at >= when - BINGE_WINDOW
                and not _left_the_season_behind(session, episode)
                and session.visibility == audience
                and not taken_down(session)
            ):
                return session
            # Whichever of those it is, the run is over and says so — which is also
            # what frees the place the new one is about to take.
            # Through the queryset: closing a run says nothing new, and a save
            # would rewrite its note — or publish again one its author took down.
            TvWatchSession.objects.filter(pk=session.pk).update(closed_at=when)
            session.closed_at = when
        try:
            # Its subject stands at the episode until the first tick settles it;
            # the row has to name something, and one episode is what a run of one
            # is about.
            with transaction.atomic():
                return TvWatchSession.objects.create(
                    user=user,
                    series=series,
                    episode=episode,
                    last_tick_at=when,
                    visibility=audience,
                )
        except IntegrityError:
            # Somebody opened the evening between the read above and this insert.
            # Theirs is the run this tick belongs to, and the constraint is the
            # only thing that was ever in a position to say so.
            return _open_run(user, series)


def _left_the_season_behind(session, episode) -> bool:
    """Whether this tick belongs to a season the run is not already on.

    A run is an evening spent on one season. Crossing into another ends it: the
    season behind has been said — whole, or as far as the evening got — and the
    episode that crosses is the beginning of something else, not more of the same.
    Carrying on would take the first sentence back, since the subject would climb
    to the series and the note be rewritten from "Finished Season 1" into
    "Watched S01E19–E20, S02E01–E02 of …", leaving the season nobody is told
    about.

    Read off the seasons the run actually holds rather than off its level, so
    that a run stored at the series — one opened before a run stopped crossing —
    keeps whatever it already covers and splits only on a season new to it.
    """
    seasons = set(session.ticks.values_list("episode__season_id", flat=True))
    return bool(seasons) and episode.season_id not in seasons


def _open_run(user, series):
    """Return the member's open run on this series, held against a second writer.

    The hold is what makes the read worth anything: without it two ticks landing
    together read the same run and settle over each other, and the note ends up
    counting whichever of them the database happened to answer second.
    """
    runs = TvWatchSession.objects.filter(user=user, series=series, closed_at__isnull=True)
    return runs.select_for_update().order_by("-last_tick_at").first()


def settle_watch_session(session, when):
    """Point a run at the nearest thing holding all of it, and let it speak.

    One episode is itself and several within a season are the season, which is
    every run there is: a tick in another season opens a run of its own rather
    than joining this one — see :func:`_left_the_season_behind`. The series is
    kept as the answer for a run that already spans two, which only a run opened
    before that rule can, because a row has to name something.

    Saving is what raises or rewrites the note — see :mod:`tv.signals` — so this
    is called once the ticks and the standing are both in place.
    """
    episodes = list(session.ticks.values_list("episode_id", "episode__season_id"))
    seasons = {season for _episode, season in episodes}
    session.show = session.season = session.episode = None
    if len(episodes) == 1:
        session.episode_id = episodes[0][0]
    elif len(seasons) == 1:
        session.season_id = seasons.pop()
    else:
        session.show = session.series
    session.last_tick_at = when
    session.save()
    return session


def resettle_after_a_tick_went(session_id, episode_id=None) -> None:
    """Put a run's note right after one of its episodes was taken back.

    A run that said "Finished Season 1" has to be able to stop saying it. Called
    once the deletion has committed, because the run has to be counted after the
    row is gone and not before.

    The standing is counted again here rather than left to whoever did the
    deleting. The note reads the standing, so a caller that forgot would leave a
    post saying a season was finished over a shelf that had already dropped back —
    and this only ever runs for a tick that belonged to a run, so it is one
    episode's worth of counting, never a sweep's.
    """
    session = TvWatchSession.objects.filter(pk=session_id).select_related("user").first()
    if session is None:
        return
    episode = TvEpisode.objects.filter(pk=episode_id).first() if episode_id else None
    if episode is not None:
        recompute_progress(session.user, episode)
    # A media server unmarking a season sends an event per episode, and workers
    # read them side by side. The lock leaves one of them to find the run empty, so
    # the post is withdrawn once, and no settle here saves a row another has deleted.
    with transaction.atomic():
        session = TvWatchSession.objects.select_for_update().filter(pk=session_id).first()
        if session is None:
            return
        if session.ticks.exists():
            settle_watch_session(session, session.last_tick_at)
            return
        # Nothing left in it, so it no longer holds the next tick open. Its post goes
        # by the shelf rule: inside the correction window the whole evening was a
        # slip, and past it what was said was said. The row has to go either way, and
        # with it the only link to that post.
        if within_correction_window(session) and not taken_down(session):
            withdraw_note(session.user, session.activity, session.ap_object_id)
        TvWatchSession.objects.filter(pk=session.pk).delete()


def leave_watch_session(watch):
    """Take a viewing out of its run, and settle what is left of the run.

    A member who grades or reviews an episode has said something about that
    episode. It leaves the run so it can carry a note of its own, answerable on
    its own, and the run's note is rewritten without it. A run left with nothing
    keeps its note where it was published, and is kept itself, closed, so that
    the note can be found again: see :func:`unsay_runs_about`. Unless the tick
    left because it is for somebody else now — then the note told its old
    audience about an episode they may no longer read, and is withdrawn.
    """
    session = watch.session
    if session is None:
        return
    moved = watch.visibility != session.visibility
    watch.session = None
    watch.save(update_fields=["session"])
    if session.ticks.exists():
        settle_watch_session(session, session.last_tick_at)
        return
    standing = session.activity is not None and not taken_down(session)
    if moved and standing:
        withdraw_note(session.user, session.activity, session.ap_object_id)
    if moved or not standing:
        TvWatchSession.objects.filter(pk=session.pk).delete()
        return
    TvWatchSession.objects.filter(pk=session.pk, closed_at__isnull=True).update(
        closed_at=timezone.now()
    )


def unsay_runs_about(watch: TvWatch) -> None:
    """Withdraw what an emptied run told about an episode now kept from its readers.

    A run left by its last tick for a grade keeps its note — it is still true —
    and so still says the episode was watched, to whoever the run was for. Once
    the episode is narrower than that, the note says it to people it is no
    longer for.
    """
    for run in _emptied_runs_about(watch):
        if narrower(run.visibility, watch.visibility) != run.visibility:
            withdraw_note(run.user, run.activity, run.ap_object_id)
            TvWatchSession.objects.filter(pk=run.pk).delete()


def withdraw_run_emptied_by(watch: TvWatch) -> None:
    """Withdraw what an emptied run told about an episode taken back inside the window.

    A grade takes a tick out of its run and leaves the run's note standing, because
    it is still true. It stops being true when that viewing is destroyed, and while
    the run is young that is the same slip as taking back a tick still inside it.
    Another viewing of the episode keeps the sentence true, so it stays.

    An old viewing cannot have sat in a young run, which spares a sweep over a long
    series a query per row. The run is locked before its activity, as
    :func:`resettle_after_a_tick_went` does, so the two neither deadlock nor both
    send a ``Delete``.
    """
    if not within_correction_window(watch):
        return
    if TvWatch.objects.filter(user=watch.user, episode_id=watch.episode_id).exists():
        return
    with transaction.atomic():
        for run in _emptied_runs_about(watch).select_for_update(of=("self",)):
            if within_correction_window(run):
                withdraw_note(run.user, run.activity, run.ap_object_id)
                TvWatchSession.objects.filter(pk=run.pk).delete()


def _emptied_runs_about(watch: TvWatch):
    """The runs left without a tick whose note still says ``watch``'s episode was watched."""
    return TvWatchSession.objects.filter(
        user=watch.user,
        episode_id=watch.episode_id,
        ticks__isnull=True,
        activity__isnull=False,
        activity__deleted_at__isnull=True,
    ).select_related("activity")


def taken_down(session: TvWatchSession) -> bool:
    """Whether the member took a run's note down: then the run has nothing more to say."""
    return session.activity is not None and session.activity.deleted_at is not None


def has_aired(subject) -> bool:
    """Whether the catalogue says this has come out yet.

    A date ahead of today means it has not: nobody has seen next month's episode,
    so no page may offer to mark it, and no POST from a page left open overnight
    may log it either. A missing date counts as out — the catalogue lists the
    thing without saying when, and refusing on an absence would lock members out
    of everything TMDB happens to date badly.

    Read on all three levels, because the sentence is the same one: a season or a
    series that has not started is no more watchable than an episode still to air.
    Only the subject's own date is read, never its children's — a series that
    premiered years ago is out, whatever it has coming next month.
    """
    aired_on = subject.first_air_date if isinstance(subject, TvShow) else subject.air_date
    return aired_on is None or aired_on <= timezone.localdate()


def released_episodes_under(subject):
    """Every episode of a container that has come out, in airing order.

    What a viewing logged at the season or the series level ticks off underneath it. An
    episode with no air date counts as out — the catalogue lists it, so somebody
    could have seen it — while one dated ahead of today never does.
    """
    today = timezone.localdate()
    if isinstance(subject, TvSeason):
        episodes = TvEpisode.objects.filter(season=subject)
    elif isinstance(subject, TvShow):
        episodes = TvEpisode.objects.filter(season__show=subject)
    else:
        return []
    return list(episodes.exclude(air_date__gt=today))


# --- Marking a subject watched, a binge at a time ---------------------------


def set_watched(
    user,
    subject,
    *,
    episodes_watched=(),
    episodes_unwatched=(),
    watched_date=None,
    watched_precision=Precision.DAY,
    rating=None,
    review="",
    spoiler=False,
    fill_only=False,
    visibility=None,
):
    """Mark ``subject`` watched: one viewing federates, its episodes tick off quietly.

    The movie shape carried up the tree. The subject-level :class:`TvWatch` is the
    single viewing that leaves this server — the analogue of a film's ``Watched``,
    holding the date, the grade and the review — while the episodes under it are
    ticked off without a note each. A season binged in one sitting travels as one
    activity, not one per episode; progress still reads from the episode rows, so
    it fills in all the same.

    ``episodes_watched`` are the leaves to tick; ``episodes_unwatched`` are the ones
    a re-open of the picker cleared, whose plain ticks are dropped (a viewing a
    member graded or reviewed on its own is kept). The caller resolves those lists —
    it is the one that ingests a season's episodes — so this stays pure database
    work. Setting the shelf to watched rides along silently: the viewing is already
    the note that says it.

    ``fill_only`` is what an import asks for: fill in what the member has not
    recorded and touch nothing they have. A grade already given is kept over the
    one arriving, a review already written is kept over the one arriving, the date
    already on the viewing stands, and a shelf they set by hand is left where they
    put it. What somebody typed here outranks what a file from elsewhere says
    about them, and an import that could overwrite it would be a reason not to run
    one.
    """
    if watched_precision == Precision.UNKNOWN:
        watched_date = None
    elif watched_date is None:
        watched_date, watched_precision = timezone.now(), Precision.DAY
    # What the member chose for the viewing goes for everything the viewing writes:
    # episodes ticked under an "only me" season are not public ticks.
    held = _subject_watch(user, subject)
    chosen = visibility or (held.visibility if held is not None else default_for(user))
    # Before anything is ticked: what this gesture finishes, it did not grade afterwards.
    finished_before = not fill_only and finish_already_said(user, subject, chosen)
    _tick_episodes(
        user, episodes_watched, watched_date, visibility=chosen, precision=watched_precision
    )
    _untick_episodes(user, episodes_unwatched)
    # The standing is settled before the viewing is written, not after, because the
    # note the viewing raises reads it: a season still coming out travels as "as
    # far as I have got" rather than as "finished", and it can only say so if the
    # count has already been taken. An episode carries no standing in the
    # interface — its viewing is the whole entry — and a member who has already put this
    # somewhere themselves is left there when this is only filling in.
    if not isinstance(subject, TvEpisode):
        if fill_only:
            recount_around_what_was_typed(user, subject)
        else:
            _take_back_giving_up(user, subject)
            recompute_progress(user, subject)
        nothing_to_pick = not episodes_watched and not episodes_unwatched
        if nothing_to_pick and not _already_tracked(user, subject):
            # Nothing was offered, so nothing could be counted: a list that named
            # no episodes, or a series whose seasons the catalogue has never
            # opened. Take them at their word. What this must NOT do is answer a
            # member who was offered the boxes and cleared every one of them —
            # that is them saying they have not seen it, and it used to be met
            # with "watched", declared over nothing at all.
            set_progress(user, subject, TvProgress.WATCHED, visibility=chosen)
    watch = _upsert_subject_watch(
        user,
        subject,
        watched_date,
        watched_precision,
        rating,
        review,
        spoiler=spoiler,
        fill_only=fill_only,
        visibility=visibility,
        sweeping=episodes_watched,
        finished_before=finished_before,
    )
    _record_the_sweep(user, watch, episodes_watched)
    restamp_the_sweep(user, watch, fill_only=fill_only)
    if isinstance(subject, TvEpisode) and speaks_on_its_own(watch):
        # Said here rather than in the view: the pencil on an episode row, the
        # log form and an import all arrive through this function, and only one
        # of them used to take the episode out of the run it was ticked in — so
        # the run went on counting it while it published a note of its own, and
        # the same episode was announced twice.
        leave_watch_session(watch)
    if not fill_only:
        # Not for an import: it promised the date already on a viewing stands.
        carry_completion_up(user, subject)
    return watch


def speaks_on_its_own(watch: TvWatch) -> bool:
    """Whether a viewing ticked in a run says something the run's note does not.

    A grade, a review, or an audience of its own: any of them takes it out of the
    run, so it carries a note of its own rather than riding in one addressed to
    somebody else.
    """
    if watch.rating is not None or watch.review:
        return True
    return watch.session_id is not None and watch.visibility != watch.session.visibility


def restamp_the_sweep(
    user: AbstractBaseUser, viewing: TvWatch | None, *, fill_only: bool = False
) -> None:
    """Give what a viewing swept in the viewing's own visibility, and recount.

    A season set to "only me" after the fact takes its episodes with it — the bare
    ticks it wrote, and the "watched" it declared over them, which rides with the
    viewing and has no note of its own — and the standing counted from them
    follows. An episode that published a note of its own keeps its audience: it
    can only change it with a ``Delete``, and nobody asked it to.
    """
    if viewing is None or viewing.episode_id is not None or viewing.subject is None:
        return
    TvProgress.objects.live().filter(
        user=user,
        derived=False,
        state=TvProgress.WATCHED,
        activity__isnull=True,
        **{container_field(viewing.subject): viewing.subject},
    ).exclude(visibility=viewing.visibility).update(visibility=viewing.visibility)
    moved = (
        TvWatch.objects.filter(
            user=user,
            swept_by=viewing,
            session__isnull=True,
            rating__isnull=True,
            review="",
            activity__isnull=True,
        )
        .exclude(visibility=viewing.visibility)
        .update(visibility=viewing.visibility)
    )
    if moved and fill_only:
        recount_around_what_was_typed(user, viewing.subject)
    elif moved:
        recompute_progress(user, viewing.subject)


def _record_the_sweep(user, viewing, episodes) -> None:
    """Point every episode this viewing swept in back at the viewing that wrote it.

    What lets a history draw one line for a season marked whole rather than
    eleven. Only the bare ones: a viewing somebody graded or reviewed, one already
    ticked off in a run of its own, or one that published a note of its own, was a
    gesture of theirs and answers to nobody. Updated through the queryset, so a
    hundred episodes raise no hundred activities — the same reason the sweep wrote
    them that way.
    """
    episodes = list(episodes)
    if not episodes or viewing is None or viewing.episode_id is not None:
        return
    TvWatch.objects.filter(
        user=user,
        episode__in=episodes,
        session__isnull=True,
        swept_by__isnull=True,
        rating__isnull=True,
        review="",
        activity__isnull=True,
    ).update(swept_by=viewing)


def episodes_covered(viewing: TvWatch) -> list[tuple[int, int]]:
    """The episodes a viewing of a season or a series covered, as season/number pairs.

    Those it swept in, and those the member ticked in its picker as it was saved
    (``viewing.sweeping``) — an episode already ticked in an evening of its own is
    claimed by nobody's sweep, and is still one this viewing says was seen.
    """
    if viewing.pk is None or viewing.episode_id is not None:
        return []
    covered = Q(swept_by=viewing)
    picked = list(getattr(viewing, "sweeping", ()))
    if picked:
        covered |= Q(episode__in=picked)
    return list(
        TvWatch.objects.filter(covered, user=viewing.user)
        .order_by("episode__season__season_number", "episode__episode_number")
        .values_list("episode__season__season_number", "episode__episode_number")
        .distinct()
    )


def finish_already_said(user, subject, visibility) -> bool:
    """Whether the member finished ``subject`` and told so to whoever ``visibility`` reaches.

    What makes a grade or words given now a rating or a review of it rather than
    the post that finishes it. Watched is not enough: a standing set by hand, or
    counted from an import's ticks, published nothing. Told means a note still
    standing, readable by everyone the new one reaches, that said this very
    subject finished — a season by its own evening or episode notes, a series by
    an evening over it or by every one of its seasons.
    """
    if isinstance(subject, TvEpisode) or progress_state(user, subject) != TvProgress.WATCHED:
        return False
    told = {
        "user": user,
        "activity__deleted_at__isnull": True,
        "activity__visibility__in": sayable_in(visibility),
    }
    if isinstance(subject, TvSeason):
        return _season_finish_told(subject, told)
    if TvWatchSession.objects.filter(
        **told, show=subject, activity__payload__object__watchState=WIRE_COMPLETE
    ).exists():
        return True
    seasons = _seasons_counted(user, subject).filter(episodes__isnull=False).distinct()
    return seasons.exists() and all(_season_finish_told(season, told) for season in seasons)


def _season_finish_told(season, told) -> bool:
    """Whether a note matching ``told`` said ``season`` was finished.

    An evening over the season says it in its own ``watchState``; an episode,
    alone or as an evening of one, says where its season stood in ``stands``; a
    viewing of the season says it in its own ``watchState``. An evening of one
    episode is always "complete" about that episode, so its ``watchState`` says
    nothing about the season.
    """
    complete = {"activity__payload__object__watchState": WIRE_COMPLETE}
    stood = {"activity__payload__object__tv__stands": WIRE_COMPLETE}
    return (
        TvWatchSession.objects.filter(**told, season=season, **complete).exists()
        or TvWatch.objects.filter(**told, season=season, **complete).exists()
        or TvWatch.objects.filter(**told, episode__season=season, **stood).exists()
        or TvWatchSession.objects.filter(**told, episode__season=season, **stood).exists()
    )


def _already_tracked(user, subject, **only) -> bool:
    """Whether the member already holds a standing on this subject, typed or counted."""
    return (
        TvProgress.objects.live()
        .filter(user=user, **{container_field(subject): subject}, **only)
        .exists()
    )


def unmark_watched(user, subject, *, forget=False):
    """Retract ``subject`` from watched, by the rule every shelf here obeys.

    Taking back "watched" at the level that published it stops the viewing
    counting anywhere — the progress bar, the roll-up, the averages — and the
    plain episode ticks under it go too, except a viewing a member graded or
    reviewed on its own, which was deliberate and not part of the sweep.
    The shelf standing is cleared with it. Clearing a child instead never lands
    here: that only drops a silent tick, so the parent's note is left untouched.

    What becomes of the note is :func:`moviebuff.shelf_rows.retract`'s to decide,
    as it is for the two shelves: a viewing of the last hour is a slip and takes
    its note down with it, an older one is marked, keeps its note published and
    tells the peers the subject has left the watched shelf. ``forget`` is the
    member asking for the note to go anyway.
    """
    field = subject_field(subject)
    for watch in TvWatch.objects.filter(user=user, **{field: subject}):
        retract(watch, forget=forget)
    _clear_bare_ticks_under(user, subject)
    if not isinstance(subject, TvEpisode):
        # Their own word goes first, because they are the one taking it back;
        # then what survived the sweep is counted again. A season whose episode
        # three they graded on its own keeps that viewing, so it lands on
        # "watching" with one seen rather than on nothing at all.
        clear_progress(user, subject)
    recompute_progress(user, subject)


# --- A finished season is dated by the day it was finished -------------------


def carry_completion_up(user, subject) -> None:
    """Move a finished season or show to the day its last episode was seen.

    A season is marked watched on the day the member marks it, and that used to
    be the end of it. But a season still airing can only be marked as far as it
    has aired — the picker offers what is out and leaves the rest — so a member
    who marks a run part-way through finishes it weeks later, one episode at a
    time. The season went on saying it was watched the day they started, here
    and on every server the note had reached.

    Only a viewing the member already holds is moved, and only forwards. Ticking
    an episode is not a way of claiming the season, and a season logged after
    its last episode was seen was logged when the member says it was.
    """
    if isinstance(subject, TvEpisode):
        season, show = subject.season, subject.season.show
    elif isinstance(subject, TvSeason):
        season, show = subject, subject.show
    elif isinstance(subject, TvShow):
        season, show = None, subject
    else:
        return
    if season is not None:
        _redate_if_finished(user, season)
    _redate_if_finished(user, show)


def _redate_if_finished(user, subject) -> None:
    """Date ``subject``'s viewing by its last episode, when every one is seen."""
    entry = logged_watch(subject, user)
    # A month, a year or no date at all is the member's own rough answer, and the
    # day an episode under it was ticked does not make it any more precise.
    if entry is None or entry.watched_precision != Precision.DAY:
        return
    finished = finished_on(user, subject)
    if finished is None:
        return
    moment, precision = finished
    if precision != Precision.DAY or moment <= entry.watched_date:
        return
    # Saved whole rather than through update_fields: the note that carries this
    # viewing is rewritten by the receiver on the way out, and it reads the row.
    entry.watched_date = moment
    entry.save()


def _is_finished(user, subject) -> bool:
    """Whether the member has logged every episode a subject holds."""
    if isinstance(subject, TvSeason):
        seasons = [subject]
    else:
        seasons = subject.seasons.all()
        if not progress_includes_specials(user):
            # The member's own answer about the specials, the same one the count
            # reads. The two used to disagree: this always dropped them, so a
            # member who counts them had a series redated as finished while the
            # standing beside it still said "watching".
            seasons = seasons.exclude(season_number=0)
        seasons = list(seasons)
    if not seasons:
        return False
    for season in seasons:
        total = max(season.episode_count, season.episodes.count())
        if not total:
            return False
        seen = (
            TvWatch.objects.filter(user=user, episode__season=season)
            .values("episode")
            .distinct()
            .count()
        )
        if seen < total:
            return False
    return True


def finished_on(user, subject):
    """When the member saw the last of a season or a series, once they have seen every episode.

    What a viewing logged on a finished season says by default: a member who
    grades a season weeks after their last episode is telling us what they
    thought of it, not that they watched it again that evening. The latest
    dated episode viewing and how precise its date is, ``(None, UNKNOWN)`` when
    none of them is dated, ``None`` while some episode is still to be seen. A
    series is read without its specials when the member does not count them,
    as :func:`_is_finished` reads it.
    """
    if isinstance(subject, TvEpisode) or not _is_finished(user, subject):
        return None
    if isinstance(subject, TvSeason):
        viewings = TvWatch.objects.filter(user=user, episode__season=subject)
    else:
        viewings = TvWatch.objects.filter(user=user, episode__season__show=subject)
        if not progress_includes_specials(user):
            viewings = viewings.exclude(episode__season__season_number=0)
    last = (
        viewings.filter(watched_date__isnull=False)
        .order_by("-watched_date")
        .values_list("watched_date", "watched_precision")
        .first()
    )
    return last or (None, Precision.UNKNOWN)


def last_episode_seen(user, subject):
    """The latest day any episode under ``subject`` was logged."""
    under = (
        {"episode__season": subject}
        if isinstance(subject, TvSeason)
        else {"episode__season__show": subject}
    )
    return TvWatch.objects.filter(user=user, **under).aggregate(last=Max("watched_date"))["last"]


def tick_episodes(user, episodes, watched_date=None, watched_precision=Precision.DAY):
    """Record that these episodes were seen, without a note for each, and return the new.

    What :func:`set_watched` does to the leaves under a subject, on its own — for
    a member who stopped a series part-way and whose progress is worth keeping
    even though nothing about the series as a whole is being marked. Their
    standing on the show follows from those ticks, so it is counted again here, as
    far as they have not typed one. A season they already keep a viewing of has said
    who it is for, and that goes for these too.
    """
    episodes = list(episodes)
    ticked = []
    # Every season they touched, not just the first one's: a list naming a run
    # across two seasons left the second with no standing at all.
    for season in TvSeason.objects.filter(pk__in={episode.season_id for episode in episodes}):
        held = _subject_watch(user, season)
        ticked += _tick_episodes(
            user,
            [episode for episode in episodes if episode.season_id == season.pk],
            watched_date or (None if watched_precision == Precision.UNKNOWN else timezone.now()),
            visibility=held.visibility if held is not None else None,
            precision=watched_precision,
        )
        recount_around_what_was_typed(user, season)
    return ticked


def _tick_episodes(
    user, episodes, watched_date, *, source=SOURCE_MANUAL, visibility=None, precision=Precision.DAY
):
    """Ensure a plain viewing exists for each episode, without a note each.

    ``bulk_create`` is the whole point: it sends no ``post_save``, so a hundred
    episodes ticked at once raise no hundred activities. An episode already logged
    is left alone rather than stacked, the way :func:`quick_watch` treats one.

    Where the viewing above came from is carried down, so that a member's history
    says a media server wrote these rather than claiming they typed them, and so
    that whatever wrote them can find them again to take them back. The reference
    is not carried with it: that names one item on the far side, one viewing of
    it, and it is unique per member — twenty episodes cannot share the string
    that makes a replayed event land on the row it already wrote.

    Returns the episodes it ticked: the others were somebody's gesture already.
    """
    episodes = list(episodes)
    if not episodes:
        return []
    already = set(
        TvWatch.objects.filter(user=user, episode__in=episodes).values_list("episode_id", flat=True)
    )
    missing = [
        TvWatch(
            user=user,
            episode=episode,
            watched_date=watched_date,
            watched_precision=precision,
            source=source,
            visibility=visibility or default_for(user),
        )
        for episode in episodes
        if episode.pk not in already
    ]
    if missing:
        TvWatch.objects.bulk_create(missing)
    return [watch.episode for watch in missing]


def _untick_episodes(user, episodes):
    """Drop the plain ticks for these episodes, keeping any graded or reviewed."""
    episodes = list(episodes)
    if not episodes:
        return
    TvWatch.objects.filter(user=user, episode__in=episodes, rating__isnull=True, review="").delete()


def _bare_ticks_under(user, subject):
    """The plain episode ticks below a show or a season, and none of the deliberate ones.

    A tick that published a note of its own is not part of any sweep, whatever it
    carries: somebody logged that episode and it said so on every server holding
    it. Dropping one fires a ``Delete`` for a post the member made themselves —
    and taking a season out of "watched" is not them unsaying that they watched
    episode one.
    """
    watches = TvWatch.objects.filter(
        user=user, rating__isnull=True, review="", activity__isnull=True
    )
    if isinstance(subject, TvShow):
        return watches.filter(episode__season__show=subject)
    if isinstance(subject, TvSeason):
        return watches.filter(episode__season=subject)
    return TvWatch.objects.none()


def _clear_bare_ticks_under(user, subject):
    """Drop every plain episode tick below a show or a season."""
    _bare_ticks_under(user, subject).delete()


def clear_ticks_from(user, subject, source):
    """Drop only the plain ticks one source swept in below a show or a season.

    What a connection takes back is what it wrote, and never what the member did.
    A viewing arriving from their media server carries its own name down onto every
    episode it ticks off, so the rows it is answerable for can be told from the
    ones somebody sat and ticked here — which is the difference between undoing
    an unwatch on the far side and quietly erasing an evening of theirs.

    A tick with a reference on it is not part of any sweep either, whoever wrote
    it. A sweep names the viewing above and leaves the episodes below it unnamed —
    one reference names one item on the far side, and twenty of them cannot share
    it — so an episode carrying one of its own is an episode that was watched and
    reported in its own right. Somebody unmarking a series months later is not
    unsaying every episode of it they scrobbled along the way.
    """
    _bare_ticks_under(user, subject).filter(source=source, source_ref="").delete()


def _subject_watch(user, subject):
    """Return the viewing that speaks for a subject: a graded or reviewed one first."""
    entries = TvWatch.objects.filter(user=user, **{subject_field(subject): subject})
    return entries.exclude(rating__isnull=True, review="").first() or entries.first()


def _upsert_subject_watch(
    user,
    subject,
    watched_date,
    watched_precision,
    rating,
    review,
    *,
    spoiler=False,
    fill_only=False,
    visibility=None,
    sweeping=(),
    finished_before=False,
):
    """Create or update the one viewing that federates on a subject's behalf.

    ``visibility`` is what the member chose, if they chose; a new viewing that
    names none takes their default, and an existing one keeps its own.
    ``sweeping`` are the episodes ticked in its picker, which its note names;
    ``finished_before`` is whether the subject was already watched, which makes
    a grade or words given now a rating or a review of it.
    """
    field = subject_field(subject)
    entry = _subject_watch(user, subject)
    if entry is None:
        entry = TvWatch(user=user, visibility=default_for(user), **{field: subject})
    entry.sweeping = sweeping
    entry.finished_before = finished_before
    if fill_only and entry.pk:
        # Only the gaps. A viewing the member already has keeps its date, and
        # keeps whatever they graded or wrote about it. A review that fills one
        # brings its spoiler warning with it: the warning is about those words.
        entry.rating = entry.rating if entry.rating is not None else rating
        if not entry.review and review:
            entry.review = review
            entry.spoiler = bool(spoiler)
        entry.filling_in = True
        entry.save()
        return entry
    entry.filling_in = fill_only
    was = (entry.watched_date, entry.watched_precision) if entry.pk else None
    entry.watched_date = watched_date
    entry.watched_precision = watched_precision
    entry.rating = rating
    entry.review = review or ""
    entry.spoiler = bool(spoiler and entry.review)
    if visibility:
        entry.visibility = visibility
    entry.save()
    carry_the_sweep(user, entry, was)
    return entry


def carry_the_sweep(user, viewing, was) -> None:
    """Settle what a viewing moved from the date ``was`` to the date it says now carries along.

    ``was`` is the date and its precision the viewing held before, ``None`` for
    a viewing just written.

    A member correcting the day they finished a season is correcting one claim,
    not twenty-four. The episodes underneath were never dated by them: they were
    swept in by this viewing and have only ever carried its word, so they follow it
    when it moves.

    Left behind, they also undid the correction on the spot.
    :func:`carry_completion_up` reads the latest of them and drags the viewing up to
    it, so a member setting an earlier day watched the old one come straight
    back, in the same request, with nothing said about it.

    Only the swept ones move. An episode ticked off on its own, or one somebody
    graded or reviewed, was a gesture of theirs and dates itself — and those are
    exactly the ones that must still be able to carry a finished season forward,
    which is the case this function has to leave alone. So is an episode whose
    day the member set themselves: moving the viewing of one episode takes it out
    of the sweep that dated it, and nothing drags it along afterwards.

    A swept episode given an audience of its own published a note, and that note
    says the day too: one still standing is saved whole, so it is rewritten with
    the day rather than left on the old one. One the member took down is moved
    without a word — saving it would publish it again.
    """
    said = {"watched_date": viewing.watched_date, "watched_precision": viewing.watched_precision}
    if was is None or was == tuple(said.values()):
        return
    if viewing.episode_id is not None:
        if viewing.swept_by_id is not None:
            TvWatch.objects.filter(pk=viewing.pk).update(swept_by=None)
            viewing.swept_by = None
        return
    # Bare as it is now, not as it was when the sweep ran: a tick swept in blank
    # and graded afterwards keeps its link to the viewing, and moving it would take
    # a day away from somebody who had since made that episode their own.
    swept = TvWatch.objects.filter(
        user=user, swept_by=viewing, rating__isnull=True, review=""
    ).exclude(**said)
    for published in swept.filter(activity__isnull=False, activity__deleted_at__isnull=True):
        published.watched_date = viewing.watched_date
        published.watched_precision = viewing.watched_precision
        published.save()
    # What is left still needs moving: the ones saved above are on the new day.
    swept.update(**said)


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
