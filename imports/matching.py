"""Find the title an imported entry names, cataloguing it when missing, and say how sure it is.

Five ways in, by strength: a pairing here, TMDB's number, the anime table, a peer, a title.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, replace

import requests
from django.conf import settings
from django.utils.translation import gettext_lazy as _

from connectors.anime_lists_connector import AnimeListsConnector, mappings_in
from connectors.tmdb_connector import TMDbConnector
from moviebuff.catalogues import MOVIE, SOURCE_MAPPING, SOURCE_TMDB
from moviebuff.sensitive import Category
from moviebuff.sensitive_titles import NOT_SHOWN, categories_of
from movies.selectors import resolve_movie
from movies.services import catalogue_movie
from movies.services import remember_external_id as remember_movie_id
from tv.models import TvEpisode, TvSeason, TvShow
from tv.numbering import stretch_at
from tv.selectors import resolve_subject
from tv.services.catalogue import TmdbUnreachable, ensure_season, ensure_show
from tv.services.external_ids import remember_external_id as remember_tv_id

# One page of TMDB results, ranked by popularity rather than by likeness.
CANDIDATES = 20

# How far TMDB may date a film from a source's year, which often counts from a festival.
YEARS_EARLIER = 1
YEARS_LATER = 2

# The most-voted namesake wins with KNOWN votes or more and BETTER_KNOWN times its runner-up's.
BETTER_KNOWN = 10
KNOWN = 100

# How far a title of the other kind may be dated from a source's year.
YEARS_APART_ACROSS_KINDS = 1

# Catalogues that number films and series apart: 603 is a film and an unrelated series.
# The wrong shelf finds something else and claims certainty; IMDb numbers share one space.
TWO_CATALOGUES = ("tmdb", "tvdb")

PEERS_ONLY = _("TMDB has not confirmed this title. Check it is the right one.")


@dataclass(frozen=True)
class Match:
    """Where an entry landed and how much that is worth: ``certain`` decides whether the row
    arrives ticked, ``note`` says why not.
    """

    movie: object = None
    show: object = None
    season: object = None
    certain: bool = False
    note: str = ""
    # Where inside the season this entry starts, for a source that numbers a
    # cour from one over a season TMDB numbers straight through.
    episode_offset: int = 0

    @property
    def found(self) -> bool:
        return bool(self.movie or self.show or self.season)


@dataclass(frozen=True)
class _Found:
    """What one of TMDB's two catalogues answered; ``dated`` is whether the year was still asked.

    A hit found only after dropping the year may be a remake.
    """

    results: list
    dated: bool


def normalise(title: str) -> str:
    """Reduce a title to what two catalogues spell alike: accents, case and punctuation go, words
    and digits stay.
    """
    stripped = unicodedata.normalize("NFKD", title or "")
    stripped = "".join(ch for ch in stripped if not unicodedata.combining(ch))
    kept = [ch if ch.isalnum() else " " for ch in stripped.casefold()]
    return " ".join("".join(kept).split())


class Matcher:
    """Find titles for a run of entries, built once per import: the TMDB client and the table are
    costly.
    """

    def __init__(self, *, connector=None, mapping=None, hidden=(Category.PORNOGRAPHY,)):
        """``hidden`` are the kinds of sensitive title left unplaced for the member."""
        self._connector = connector
        self._hidden = set(hidden)
        # TMDB's search leaves out what it flags adult unless asked.
        self._adult = Category.PORNOGRAPHY not in self._hidden
        # Read on first use: a Letterboxd list never needs the table, and a re-imported anime list
        # only reads it for a cour's start.
        self._mapping = mapping
        self._mapping_read = mapping is not None

    @property
    def connector(self):
        if self._connector is None:
            self._connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        return self._connector

    def match(self, entry) -> Match:
        """Return where ``entry`` lands in this catalogue, a hidden kind of title nowhere."""
        found = self._placed(entry)
        if self._hidden.intersection(categories_of(found.movie or found.show or found.season)):
            return Match(note=NOT_SHOWN)
        return found

    def _placed(self, entry) -> Match:
        if entry.lone_episode:
            return self._the_episode(entry)
        found = self._by_known_id(entry)
        if found is None:
            found = self._by_tmdb_id(entry)
        if found is None:
            found = self._by_tmdb_find(entry)
        if found is None:
            found = self._by_mapping(entry)
        if found is None:
            found = self._on_a_peers_word(entry)
        if found is None:
            found = self._by_title(entry)
        return self._down_to_the_season(entry, found)

    def _down_to_the_season(self, entry, found) -> Match:
        """Narrow a series onto the one season the entry was counting.

        A media server keeps no season number: landing on the show would tick the wrong episodes.
        """
        if entry.season_number is None or found.show is None or found.season is not None:
            return found
        try:
            stretch = stretch_at(
                show=found.show,
                season_number=entry.season_number,
                episode_numbers=entry.episode_numbers or range(1, entry.episodes_watched + 1),
                total=entry.episodes_total,
                connector=self.connector,
            )
        except TmdbUnreachable:
            stretch = None
        if stretch is None:
            return replace(
                found,
                certain=False,
                note=_("The season this entry covers could not be read from TMDB."),
            )
        placed = replace(found, season=stretch.season, episode_offset=stretch.offset)
        if stretch.certain:
            return placed
        return replace(
            placed,
            certain=False,
            note=_(
                "This season does not hold the same number of episodes on TMDB and in "
                "your library. Check it is the right one."
            ),
        )

    def _by_known_id(self, entry, *, believe_peers: bool = False) -> Match | None:
        """Answer from a number this catalogue already paired with a title.

        The kind picks the shelf (the only one for a number meaning two things); others try both.
        """
        for provider, value in (entry.ids or {}).items():
            for is_movie in _shelves_for(entry, provider):
                found = _paired(provider, value, is_movie=is_movie, believe_peers=believe_peers)
                if found is not None:
                    return self._where_the_cour_starts(entry, found)
        return None

    def _where_the_cour_starts(self, entry, found) -> Match:
        """Put back where inside its season a cour begins: a pairing keeps only the season."""
        mal_id = (entry.ids or {}).get("mal")
        if not mal_id or found.season is None:
            return found
        mapping = self._mappings().get(str(mal_id))
        if (
            mapping is None
            or mapping.tmdb_id != found.season.show.tmdb_id
            or mapping.season_number != found.season.season_number
        ):
            return found
        return replace(found, episode_offset=mapping.episode_offset)

    def _by_tmdb_id(self, entry) -> Match | None:
        """Catalogue what a TMDB number names instead of searching for its title.

        The declared kind is believed: the same number is a film and an unrelated series.
        """
        tmdb_id = _tmdb_number(entry.ids)
        if tmdb_id is None:
            return None
        if entry.is_movie:
            movie = catalogue_movie(tmdb_id, connector=self.connector)
            return Match(movie=movie, certain=True) if movie is not None else None
        show = ensure_show(tmdb_id, connector=self.connector)
        return Match(show=show, certain=True) if show is not None else None

    def _by_tmdb_find(self, entry) -> Match | None:
        """Ask TMDB which title another catalogue's number (IMDb, TheTVDB) names.

        TheTVDB numbers are only put to series: its films live in another space.
        """
        asked = [("imdb", "imdb_id")]
        if not entry.is_movie:
            asked.append(("tvdb", "tvdb_id"))
        for provider, source in asked:
            value = str((entry.ids or {}).get(provider) or "").strip()
            if not value:
                continue
            try:
                tmdb_id = self.connector.find_tmdb_id(value, source, is_movie=entry.is_movie)
            except (requests.RequestException, ValueError):
                return None
            if not tmdb_id:
                continue
            if entry.is_movie:
                movie = catalogue_movie(tmdb_id, connector=self.connector)
                if movie is not None:
                    return Match(movie=movie, certain=True)
            else:
                show = ensure_show(tmdb_id, connector=self.connector)
                if show is not None:
                    return Match(show=show, certain=True)
        return None

    def _the_episode(self, entry) -> Match:
        """Place an episode the source names by its own number alone, as IMDb does.

        Order: a pairing, TMDB, a peer's word unticked; a title search finds only the series.
        """
        found = self._known_episode(entry, believe_peers=False)
        if found is None:
            found = self._find_episode(entry)
        if found is not None and found.found:
            return found
        # TMDB had no answer, or could not be reached: a peer's word is still worth
        # offering, and the reason TMDB gave stands when there is none.
        offered = self._known_episode(entry, believe_peers=True)
        if offered is not None:
            return replace(offered, certain=False, note=PEERS_ONLY)
        return found or Match(note=_("TMDB does not say which episode this is."))

    def _known_episode(self, entry, *, believe_peers) -> Match | None:
        for provider, value in (entry.ids or {}).items():
            subject = resolve_subject(provider, value, believe_peers=believe_peers)
            if isinstance(subject, TvEpisode):
                return _episode_match(entry, subject)
        return None

    def _find_episode(self, entry) -> Match | None:
        """Ask TMDB where it files the episode IMDb numbers, and file the pairing."""
        value = str((entry.ids or {}).get("imdb") or "").strip()
        if not value:
            return None
        try:
            place = self.connector.find_episode(value, "imdb_id")
        except (requests.RequestException, ValueError):
            return Match(note=_("TMDB could not be reached while looking this up."))
        if place is None:
            return None
        show_id, season_number, episode_number = place
        show = ensure_show(show_id, connector=self.connector)
        season = ensure_season(show, season_number, connector=self.connector) if show else None
        episode = season.episodes.filter(episode_number=episode_number).first() if season else None
        if episode is None:
            return Match(note=_("The season this entry covers could not be read from TMDB."))
        remember_tv_id(episode, "imdb", value, source=SOURCE_TMDB)
        return _episode_match(entry, episode)

    def _by_mapping(self, entry) -> Match | None:
        """Turn a MyAnimeList number into a TMDB anchor, filing the pairing as used.

        If the list's kind and the table's placement disagree: used, but not certain or filed.
        """
        mal_id = (entry.ids or {}).get("mal")
        if not mal_id:
            return None
        mapping = self._mappings().get(str(mal_id))
        if mapping is None:
            return None
        agreed = (mapping.kind == MOVIE) == entry.is_movie
        disagreement = (
            ""
            if agreed
            else _(
                "Your list calls this a movie and the correspondence table places it "
                "under a series, or the other way round. Check it is the right title."
            )
        )
        if mapping.kind == MOVIE:
            movie = catalogue_movie(mapping.tmdb_id, connector=self.connector)
            if movie is None:
                return None
            if agreed:
                _remember(remember_movie_id, movie, mapping.ids)
            return Match(movie=movie, certain=agreed, note=disagreement)
        show = ensure_show(mapping.tmdb_id, connector=self.connector)
        if show is None:
            return None
        if mapping.season_number is None:
            if agreed:
                _remember(remember_tv_id, show, mapping.ids)
            return Match(show=show, certain=agreed, note=disagreement)
        season = ensure_season(show, mapping.season_number, connector=self.connector)
        if season is None:
            # The series is here but its season is not, which TMDB alone can settle: offered
            # unticked beats nothing.
            return Match(
                show=show,
                note=_("The season this entry covers could not be read from TMDB."),
            )
        if agreed:
            _remember(remember_tv_id, season, mapping.ids)
        return Match(
            show=show,
            season=season,
            certain=agreed,
            note=disagreement,
            # Two cours of one season are two entries on the list and one season
            # here, and this is the only thing that tells them apart.
            episode_offset=mapping.episode_offset,
        )

    def _on_a_peers_word(self, entry) -> Match | None:
        """Offer the title another server paired with one of the entry's numbers: never ticked."""
        found = self._by_known_id(entry, believe_peers=True)
        if found is None:
            return None
        return replace(found, certain=False, note=PEERS_ONLY)

    def _mappings(self) -> dict:
        """Return the correspondence table indexed by MyAnimeList number."""
        if not self._mapping_read:
            self._mapping_read = True
            self._mapping = _mapping_by_mal_id(AnimeListsConnector().fetch())
        return self._mapping or {}

    def _by_title(self, entry) -> Match:
        """Look the title up in the catalogue the source named, then the other.

        Letterboxd files series as films: the other is asked when inexact or of another year,
        certain only for the one series of that exact title and year.
        """
        own = self._search(entry, entry.is_movie)
        if own is None:
            return Match(note=_("TMDB could not be reached while looking this up."))
        exact = _exactly_named(entry.title, own.results, entry.is_movie)
        if exact and (own.dated or not entry.year or not entry.is_movie):
            return self._take(entry, exact, own, is_movie=entry.is_movie, exact=True)
        crossed = self._search(entry, not entry.is_movie) or _Found([], False)
        if exact:
            series = _exactly_named(entry.title, crossed.results, not entry.is_movie)
            if not (crossed.dated and series):
                return self._take(entry, exact, own, is_movie=True, exact=True)
            match = self._take(entry, series, crossed, is_movie=False, exact=True)
            if any(_in_its_years(entry, film, True, earlier=YEARS_EARLIER) for film in exact):
                return _doubted_series(match)
            return match
        exact = [
            result
            for result in _exactly_named(entry.title, crossed.results, not entry.is_movie)
            if _near_its_year(entry, result)
        ]
        if exact:
            return self._take(entry, exact, crossed, is_movie=not entry.is_movie, exact=True)
        if own.results:
            return self._take(entry, own.results, own, is_movie=entry.is_movie, exact=False)
        if crossed.results:
            return self._take(
                entry, crossed.results, crossed, is_movie=not entry.is_movie, exact=False
            )
        return Match(note=_("Nothing on TMDB answers to this title."))

    def _take(self, entry, results, found, *, is_movie, exact) -> Match:
        """Catalogue the first of these, and say how much it is worth.

        Certain means the given kind, one exact title match and any year still on the question.
        """
        if exact:
            results = _far_better_known(entry, results, is_movie)
        note = _why(entry, results, found, is_movie=is_movie, exact=exact)
        if exact and not note and not _in_its_years(entry, results[0], is_movie):
            note = _("TMDB dates this title %(found)s, not %(year)s.") % {
                "found": _year_of(results[0]),
                "year": entry.year,
            }
        return self._catalogue(entry, results[0], is_movie, certain=not note, note=note)

    def _search(self, entry, is_movie) -> _Found | None:
        """Ask one catalogue for the title, narrowed by year, then widened."""
        try:
            results = _not_earlier(entry, self._ask(entry.title, entry.year, is_movie), is_movie)
            if not results and entry.year:
                # A film catalogued under its finishing year, or a series dated by its first
                # season, is found by title alone.
                widened = _not_earlier(entry, self._ask(entry.title, None, is_movie), is_movie)
                return _Found(widened[:CANDIDATES], False)
        except (requests.RequestException, ValueError):
            return None
        return _Found(results[:CANDIDATES], bool(entry.year))

    def _ask(self, title, year, is_movie):
        if is_movie:
            return self.connector.search_movie(title, year=year, adult=self._adult) or []
        return self.connector.search_tv(title, year=year, adult=self._adult) or []

    def _catalogue(self, entry, result, is_movie, *, certain=False, note=""):
        """Bring the film or show a search result names into this catalogue."""
        tmdb_id = result.get("id")
        if not tmdb_id:
            return Match(note=_("Nothing on TMDB answers to this title."))
        if is_movie:
            movie = catalogue_movie(tmdb_id, data=result, connector=self.connector)
            if movie is None:
                return Match(note=_("TMDB could not be reached while looking this up."))
            return Match(movie=movie, certain=certain, note=note)
        show = ensure_show(tmdb_id, connector=self.connector)
        if show is None:
            return Match(note=_("TMDB could not be reached while looking this up."))
        return Match(show=show, certain=certain, note=note)


def _shelves_for(entry, provider) -> tuple[bool, ...]:
    """Which catalogues a number may be looked for in, the entry's own kind first."""
    own = bool(entry.is_movie)
    if str(provider).strip().lower() in TWO_CATALOGUES:
        return (own,)
    return (own, not own)


def _paired(provider, value, *, is_movie, believe_peers) -> Match | None:
    """Return what one catalogue has already filed under this number, if anything."""
    if is_movie:
        movie = resolve_movie(provider, value, believe_peers=believe_peers)
        return Match(movie=movie, certain=True) if movie is not None else None
    subject = resolve_subject(provider, value, believe_peers=believe_peers)
    return _tv_match(subject, certain=True) if subject is not None else None


def _tv_match(subject, *, certain) -> Match:
    """Shape a resolved TV subject as a match, keeping its show so the review page can group
    seasons.
    """
    if isinstance(subject, TvSeason):
        return Match(show=subject.show, season=subject, certain=certain)
    if isinstance(subject, TvEpisode):
        # A source numbering a whole cour as one title names no episode, but a peer's id might:
        # the season is the level tracked.
        return Match(show=subject.season.show, season=subject.season, certain=certain)
    if isinstance(subject, TvShow):
        return Match(show=subject, certain=certain)
    return Match()


def _episode_match(entry, episode) -> Match:
    """Land a lone episode on its season, offset so the entry's one number is its place."""
    return Match(
        show=episode.season.show,
        season=episode.season,
        certain=True,
        episode_offset=max(episode.episode_number - entry.episode_numbers[0], 0),
    )


def _tmdb_number(ids) -> int | None:
    """Read TMDB's own number out of what a source handed over; anything else under that name is
    passed over.
    """
    value = (ids or {}).get("tmdb")
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _remember(remember, subject, ids):
    """File the ids the correspondence table gave, so step 1 answers next time."""
    for provider, value in (ids or {}).items():
        remember(subject, provider, value, source=SOURCE_MAPPING)


def _mapping_by_mal_id(entries) -> dict:
    """Index the correspondence table by MyAnimeList number, dropping a number named twice.

    Two answers are no answer (6 of 200 titles, handed over unticked).
    """
    if not entries:
        return {}
    found: dict[str, object] = {}
    seen_twice = set()
    for mapping in mappings_in(entries):
        mal_id = mapping.ids.get("mal")
        if not mal_id:
            continue
        if mal_id in found:
            seen_twice.add(mal_id)
            continue
        found[mal_id] = mapping
    for mal_id in seen_twice:
        del found[mal_id]
    return found


def _why(entry, results, found, *, is_movie, exact) -> str:
    """Say, in one line for the review page, what is short of certain; empty means certain."""
    said = []
    if is_movie != entry.is_movie and not _the_series_it_names(entry, results, found, exact=exact):
        said.append(
            _("Your export named this a movie, and this is a series of that name.")
            if entry.is_movie
            else _("Your export named this a series, and this is a movie of that name.")
        )
    if not exact:
        said.append(_("No exact match; this is the closest."))
    elif len(results) > 1:
        said.append(_("Several titles match this one exactly."))
    if entry.year and not found.dated:
        said.append(
            _("Nothing came back for %(year)s; this is the same title from another year.")
            % {"year": entry.year}
        )
    return " ".join(str(line) for line in said)


def _the_series_it_names(entry, results, found, *, exact) -> bool:
    """Whether a source's movie is the one series of its exact title, first aired that year."""
    return (
        entry.is_movie
        and exact
        and found.dated
        and len(results) == 1
        and bool(entry.year)
        and _year_of(results[0]) == entry.year
    )


def _doubted_series(match) -> Match:
    """Untick a series that stood in for a film still dated within its years."""
    note = _("Your export named this a movie, and this is a series of that name.")
    return replace(match, certain=False, note=note)


def _far_better_known(entry, results, is_movie) -> list:
    """Narrow exact films to the one far better known than its namesakes."""
    if not is_movie or len(results) < 2:
        return results
    best, runner_up = sorted(results, key=_votes, reverse=True)[:2]
    if (
        _votes(best) >= KNOWN
        and _votes(best) >= BETTER_KNOWN * _votes(runner_up)
        and not _known_namesake_in_its_year(entry, best, results)
    ):
        return [best]
    return results


def _votes(result) -> int:
    return result.get("vote_count") or 0


def _known_namesake_in_its_year(entry, best, results) -> bool:
    """Whether a known namesake carries the source's very year that the most voted does not."""
    if not entry.year or _year_of(best) == entry.year:
        return False
    return any(_year_of(result) == entry.year and _votes(result) >= KNOWN for result in results)


def _exactly_named(title, results, is_movie) -> list:
    """Return the results whose own title, in either language, is this one."""
    wanted = normalise(title)
    if not wanted:
        return []
    keys = ("title", "original_title") if is_movie else ("name", "original_name")
    return [
        result
        for result in results
        if any(normalise(result.get(key) or "") == wanted for key in keys)
    ]


def _year_of(result) -> int | None:
    """Return the year TMDB dates a search result by, ``None`` when it gives none."""
    day = result.get("release_date") or result.get("first_air_date") or ""
    try:
        return int(day[:4])
    except ValueError:
        return None


def _not_earlier(entry, results, is_movie) -> list:
    """Drop the films TMDB dates too long before the source's year to be the one it means."""
    if not (is_movie and entry.year):
        return list(results)
    earliest = entry.year - YEARS_EARLIER
    return [result for result in results if (_year_of(result) or earliest) >= earliest]


def _in_its_years(entry, result, is_movie, earlier=0) -> bool:
    """Whether a film's year is from `earlier` before the source's to a festival's delay after."""
    year = _year_of(result)
    if not (is_movie and entry.year and year):
        return True
    return entry.year - earlier <= year <= entry.year + YEARS_LATER


def _near_its_year(entry, result) -> bool:
    """Whether a title of the other kind is dated within a year of the source's."""
    year = _year_of(result)
    return not (entry.year and year) or abs(year - entry.year) <= YEARS_APART_ACROSS_KINDS
