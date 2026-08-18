"""Find the title an imported entry names, cataloguing it when it is missing.

Three ways in, tried in order of how much they prove:

1. **An identifier already paired here.** Certain, and free: the pairing was
   established once and every import after the first reads it back.
2. **The anime correspondence table.** A MyAnimeList number is not something a
   title search could recover — the same anime is romanised three ways and cut
   into cours nobody else numbers alike — so the table is what turns it into a
   TMDB anchor, and the pairing it gives is filed so step 1 answers next time.
3. **The title, asked of TMDB.** All a Letterboxd export leaves to go on. A
   title and a year that match exactly, and match one film, is as good as an
   identifier. Anything less is a guess, and a guess is handed to the member
   rather than acted on. Both catalogues are asked, because a source is not
   always in a position to know which of the two it is handing over.

Nothing here writes to a member's account. It finds the title, catalogues it if
this server does not hold it, and says how sure it is; whether that becomes a
viewing is decided later, by the member, and written by :mod:`imports.services`.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

import requests
from django.conf import settings
from django.utils.translation import gettext_lazy as _

from connectors.anime_lists_connector import AnimeListsConnector, mappings_in
from connectors.tmdb_connector import TMDbConnector
from moviebuff.catalogues import MOVIE, SOURCE_MAPPING
from movies.selectors import resolve_movie
from movies.services import catalogue_movie
from movies.services import remember_external_id as remember_movie_id
from tv.models import TvEpisode, TvSeason, TvShow
from tv.selectors import resolve_subject
from tv.services import ensure_season, ensure_show
from tv.services import remember_external_id as remember_tv_id

# The number of TMDB search results looked at. Past the first few the ranking has
# stopped meaning anything, and a title that is not in them is not going to be
# recognised by reading further down.
CANDIDATES = 5


@dataclass(frozen=True)
class Match:
    """Where an entry landed, and how much that is worth.

    ``certain`` is what decides whether the member finds the row ticked or has
    to tick it themselves. ``note`` says why when it is not, in words meant to
    be read on the review page.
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
    """What one of TMDB's two catalogues answered, and how it was asked.

    ``dated`` is whether the year was still on the question when these came
    back. A search that found nothing for the year given and something without
    it has answered a different question, and the difference is what stands
    between a title that is the same film and a title that is a remake.
    """

    results: list
    dated: bool


def normalise(title: str) -> str:
    """Reduce a title to what two catalogues can be expected to spell alike.

    Accents, case and punctuation are where the same film is written two ways —
    "Mission: Impossible – Dead Reckoning" against "Mission Impossible Dead
    Reckoning" — and none of them tells two films apart. What is left is words
    and digits, which do.
    """
    stripped = unicodedata.normalize("NFKD", title or "")
    stripped = "".join(ch for ch in stripped if not unicodedata.combining(ch))
    kept = [ch if ch.isalnum() else " " for ch in stripped.casefold()]
    return " ".join("".join(kept).split())


class Matcher:
    """Find titles for a run of entries, keeping what it learns along the way.

    Built once per import and reused, because both of the expensive things it
    needs — the TMDB client and the correspondence table — are worth paying for
    once across a whole list rather than once per title.
    """

    def __init__(self, *, connector=None, mapping=None):
        self._connector = connector
        # Read on first use, and only by an import that needs it: a Letterboxd
        # list never asks, and a second import of the same anime list resolves
        # from the pairings the first one filed without downloading anything.
        self._mapping = mapping
        self._mapping_read = mapping is not None

    @property
    def connector(self):
        if self._connector is None:
            self._connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        return self._connector

    def match(self, entry) -> Match:
        """Return where ``entry`` lands in this catalogue."""
        found = self._by_known_id(entry)
        if found is not None:
            return found
        found = self._by_mapping(entry)
        if found is not None:
            return found
        return self._by_title(entry)

    # --- 1. An identifier already paired with a title here --------------------

    def _by_known_id(self, entry) -> Match | None:
        for provider, value in (entry.ids or {}).items():
            movie = resolve_movie(provider, value)
            if movie is not None:
                return Match(movie=movie, certain=True)
            subject = resolve_subject(provider, value)
            if subject is not None:
                return _tv_match(subject, certain=True)
        return None

    # --- 2. The anime correspondence table ------------------------------------

    def _by_mapping(self, entry) -> Match | None:
        """Turn a MyAnimeList number into a TMDB anchor, and catalogue what it names.

        The pairing is filed as it is used, so the same list imported again — or
        any other member's — resolves at step 1 without reading the table.

        The table decides what a title *is*, because it is the one that knows
        where TMDB catalogues it. Where the two disagree — the list calling
        something a film and the table placing it under a series — the pairing
        is still used, since contradicting it would leave two identities for one
        title, but it is not treated as certain, and it is not filed. Filing it
        is what would make the next import certain of it, which is the opposite
        of leaving the disagreement for the member to settle.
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
                "Your list calls this a film and the correspondence table places it "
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
            # The series is here and the season it names is not, which TMDB alone
            # can settle. Offering the series is better than offering nothing,
            # and saying so is what keeps it from being ticked by default.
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

    def _mappings(self) -> dict:
        """Return the correspondence table indexed by MyAnimeList number."""
        if not self._mapping_read:
            self._mapping_read = True
            self._mapping = _mapping_by_mal_id(AnimeListsConnector().fetch())
        return self._mapping or {}

    # --- 3. The title, asked of TMDB ------------------------------------------

    def _by_title(self, entry) -> Match:
        """Look the title up, in the catalogue the source named and in the other.

        A source says what it thinks a title is, and is not always in a position
        to know. Letterboxd files everything as a film because films are nearly
        all it holds, so the series a member logged there arrive here calling
        themselves films; asking only TMDB's film catalogue is what leaves those
        rows with nothing at all.

        The source's own kind is asked first and believed when it answers
        exactly. The other is asked only when it does not, and never comes back
        certain: the source did say otherwise, and which of the two was right is
        the member's to say.
        """
        own = self._search(entry, entry.is_movie)
        if own is None:
            return Match(note=_("TMDB could not be reached while looking this up."))
        exact = _exactly_named(entry.title, own.results, entry.is_movie)
        if exact:
            return self._take(entry, exact, own, is_movie=entry.is_movie, exact=True)
        crossed = self._search(entry, not entry.is_movie) or _Found([], False)
        exact = _exactly_named(entry.title, crossed.results, not entry.is_movie)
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

        Certainty is what is left when there is nothing to say about a match:
        the kind the source gave, one title matching it exactly, and the year
        still on the question that found it. Anything worth writing on the
        review page is, by that measure, a reason not to tick the row.
        """
        note = _why(entry, results, found, is_movie=is_movie, exact=exact)
        return self._catalogue(
            entry, results[0], is_movie, certain=not note and bool(entry.year), note=note
        )

    def _search(self, entry, is_movie) -> _Found | None:
        """Ask one catalogue for the title, narrowed by year, then widened."""
        try:
            results = self._ask(entry.title, entry.year, is_movie)
            if not results and entry.year:
                # A film catalogued under the year it was finished rather than
                # released — or a series TMDB dates by its first season — is
                # found by the title alone, and judged on what comes back.
                return _Found(self._ask(entry.title, None, is_movie)[:CANDIDATES], False)
        except (requests.RequestException, ValueError):
            return None
        return _Found(results[:CANDIDATES], bool(entry.year))

    def _ask(self, title, year, is_movie):
        if is_movie:
            return self.connector.search_movie(title, year=year) or []
        return self.connector.search_tv(title, year=year) or []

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


def _tv_match(subject, *, certain) -> Match:
    """Shape a resolved TV subject as a match, keeping its show alongside it.

    The show is filled whichever level resolved, so the review page can group a
    series' seasons under it without opening every row to find out which series
    it belongs to.
    """
    if isinstance(subject, TvSeason):
        return Match(show=subject.show, season=subject, certain=certain)
    if isinstance(subject, TvEpisode):
        # A source that numbers a whole cour as one title never names an episode,
        # but an id filed by a peer might; the season it sits in is the level this
        # catalogue tracks a list entry at.
        return Match(show=subject.season.show, season=subject.season, certain=certain)
    if isinstance(subject, TvShow):
        return Match(show=subject, certain=certain)
    return Match()


def _remember(remember, subject, ids):
    """File the ids the correspondence table gave, so step 1 answers next time."""
    for provider, value in (ids or {}).items():
        remember(subject, provider, value, source=SOURCE_MAPPING)


def _mapping_by_mal_id(entries) -> dict:
    """Index the correspondence table by the number MyAnimeList knows a title by.

    Only the pairings the table states unambiguously — :func:`mappings_in` drops
    the rest — and a number the table names twice is dropped here too, since two
    answers are no answer. In the list this was measured against, that cost six
    titles out of two hundred, which fall through to a title search and are
    handed to the member unticked.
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
    """Say, in one line the review page can show, what is short of certain here.

    Everything a member would need to know before agreeing to a match, and
    nothing when there is nothing: an empty line is what a certain match looks
    like, which is why the caller reads it as one.
    """
    said = []
    if is_movie != entry.is_movie:
        said.append(
            _("Your export named this a film, and this is a series of that name.")
            if entry.is_movie
            else _("Your export named this a series, and this is a film of that name.")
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
