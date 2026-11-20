"""Find the title an imported entry names, cataloguing it when it is missing.

Five ways in, tried in order of how much they prove:

1. **An identifier already paired here.** Certain, and free: the pairing was
   established once and every import after the first reads it back. Certain of
   the number, that is, and not of which shelf it belongs on — so what the entry
   calls itself decides which catalogue the number is put to, and for a number a
   catalogue keeps two of it decides the only one it is put to at all. A pairing
   only another server made is not one of them: the first server to claim a
   number keeps it until a better source says otherwise, so it waits for step 4.
2. **TMDB's own number, handed over by the source.** A media server's library
   carries the numbers TMDB catalogues by, and such a number does not suggest a
   title — it names one. So it is brought straight in rather than turned back
   into words and searched for, which could only be less certain, and which on a
   title somebody has filmed twice would sometimes land on the wrong one. An
   IMDb or TheTVDB number names a title as surely, once TMDB has said which of
   its own it keeps that number beside.
3. **The anime correspondence table.** A MyAnimeList number is not something a
   title search could recover — the same anime is romanised three ways and cut
   into cours nobody else numbers alike — so the table is what turns it into a
   TMDB anchor, and the pairing it gives is filed so step 1 answers next time.
4. **A pairing only another server made.** Offered, never ticked.
5. **The title, asked of TMDB.** All a Letterboxd export leaves to go on. A
   title and a year that match exactly, and match one film, is as good as an
   identifier. Anything less is a guess, and a guess is handed to the member
   rather than acted on. Both catalogues are asked, because a source is not
   always in a position to know which of the two it is handing over.

An episode a source names by its own number alone, without its series or its
place, goes none of these ways: only a catalogue keeping that number can say
where it sits, so it is placed by the number or not at all.

Whichever of them answered, a row that named a season of a series is narrowed
onto that season before it is handed back. The numbers a source carries always
name the series — no catalogue numbers a season in a space a media server keeps
— so the season is said beside them, and the narrowing is where the two are put
back together.

Nothing here writes to a member's account. It finds the title, catalogues it if
this server does not hold it, and says how sure it is; whether that becomes a
viewing is decided later, by the member, and written by :mod:`imports.services`.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, replace

import requests
from django.conf import settings
from django.utils.translation import gettext_lazy as _

from connectors.anime_lists_connector import AnimeListsConnector, mappings_in
from connectors.tmdb_connector import TMDbConnector
from imports.sources import a_lone_episode
from moviebuff.catalogues import MOVIE, SOURCE_MAPPING, SOURCE_TMDB
from movies.selectors import resolve_movie
from movies.services import catalogue_movie
from movies.services import remember_external_id as remember_movie_id
from tv.models import TvEpisode, TvSeason, TvShow
from tv.numbering import stretch_at
from tv.selectors import resolve_subject
from tv.services import TmdbUnreachable, ensure_season, ensure_show
from tv.services import remember_external_id as remember_tv_id

# One page of TMDB results, ranked by popularity rather than by likeness.
CANDIDATES = 20

# How far TMDB may date a film from a source's year, which often counts from a festival.
YEARS_EARLIER = 1
YEARS_LATER = 2

# How far a title of the other kind may be dated from a source's year.
YEARS_APART_ACROSS_KINDS = 1

# The catalogues that number their films and their series apart, each from one.
# 603 is a film on TMDB and also an unrelated series, so a number of theirs read
# on the wrong shelf does not fail to find anything — it finds something else,
# and says it is certain. TheTVDB does the same: Wikidata files its film numbers
# on films and TMDB its series numbers on series. An IMDb number is one space for
# both and carries no such trap.
TWO_CATALOGUES = ("tmdb", "tvdb")

PEERS_ONLY = _(
    "Only another server pairs this title with the number your list "
    "gives. Check it is the right title."
)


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
        # from the pairings the first one filed, reading the table only for a
        # cour that lands on a season, to learn where in it the cour begins.
        self._mapping = mapping
        self._mapping_read = mapping is not None

    @property
    def connector(self):
        if self._connector is None:
            self._connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        return self._connector

    def match(self, entry) -> Match:
        """Return where ``entry`` lands in this catalogue."""
        if a_lone_episode(entry):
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

        Every way in above answers with a series, because a series is what the
        numbers a source carries name — a media server keeps no catalogue number
        for a season, so a season of one arrives as the show's numbers and a
        figure saying which part of it this is. Landing that on the show would
        mean the count beside it, three episodes of season five, ticking off the
        first three episodes of season one, which is not something the member
        would ever notice being wrong.

        The correspondence table has already said which season it meant, and by a
        surer route — it names the season outright, and knows where inside one a
        cour begins. Its answer stands.

        A media server's figure is not always TMDB's: see :mod:`tv.numbering`, which
        says where such a season sits, as a stretch of TMDB's when TMDB files the
        show as one long one. A season nothing places leaves the series, unticked
        and with the reason on it, rather than a count landing where it does not
        belong.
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

    # --- 1. An identifier already paired with a title here --------------------

    def _by_known_id(self, entry, *, believe_peers: bool = False) -> Match | None:
        """Answer from a number this catalogue has already paired with a title.

        The entry's own kind decides which shelf is looked on first, and for a
        number that means one thing among films and another among series it
        decides the only shelf looked on. Nothing weighs the two answers against
        each other, because there is nothing to weigh: both are pairings filed as
        certain, so the first one reached is the one returned, and a media
        server's library — the first source to hand over TMDB numbers for series
        as well as films — would otherwise file somebody's evening under whatever
        film happened to be catalogued under the series' figure.

        For every other identifier both shelves are still asked. A source is not
        always right about which of the two it is handing over — a list-keeping
        site that mostly holds films calls everything one — and an identifier
        those sites share is one number naming one thing wherever it is filed.
        """
        for provider, value in (entry.ids or {}).items():
            for is_movie in _shelves_for(entry, provider):
                found = _paired(provider, value, is_movie=is_movie, believe_peers=believe_peers)
                if found is not None:
                    return self._where_the_cour_starts(entry, found)
        return None

    def _where_the_cour_starts(self, entry, found) -> Match:
        """Put back where inside its season a cour begins, which a pairing does not keep.

        A pairing names the season and nothing more, so a list's second cour found
        by it would tick the season's first episodes. The table still knows, as
        long as it places the number on the same season.
        """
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

    # --- 2. TMDB's own number, handed over by the source ----------------------

    def _by_tmdb_id(self, entry) -> Match | None:
        """Catalogue what a TMDB number names, instead of searching for its title.

        Step 1 answers only for a number some earlier import already paired with
        a row here, which is nothing at all on a member's first one. But TMDB's
        number is not evidence about a title, it is the title's name in the
        catalogue both sides are reading — so there is nothing left to establish,
        and bringing the film or the show in is the whole of the work.

        The kind the entry declares is believed, unlike at step 5, because the
        same number means one film and one unrelated series. A source carrying
        TMDB numbers read them off TMDB itself and knows which of the two shelves
        it took them from; guessing again here would only lose that.

        ``None`` when the entry names no such number, and when TMDB cannot be
        reached — the ways below still have their turn, and the last of them says
        so to the member rather than failing silently.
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
        """Ask TMDB which of its titles another catalogue's number names.

        TMDB keeps the IMDb and TheTVDB numbers of what it catalogues, so a source
        that carries only those — TV Time numbered every series by TheTVDB's — is
        answered as surely as one carrying TMDB's own. TheTVDB's numbers are only
        put to series: its films are numbered in another space, which TMDB does not
        keep. ``None`` when neither number answers, or TMDB cannot be reached.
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

    # --- An episode named by its number alone ---------------------------------

    def _the_episode(self, entry) -> Match:
        """Place an episode the source names by its own number, and nothing else.

        IMDb rates and checks in single episodes under the episode's number and
        says nothing of where it sits: no series, no season, no place in it. Only
        a catalogue keeping that number can say, so the title is never searched
        for — "Breaking Bad: Ozymandias" finds the series at best, and the series
        is not what was seen. The episode lands as its season, offset to its
        place, which is how every other source's episodes are written.

        A pairing filed here comes first, then TMDB, then a peer's word, which is
        offered unticked like any other.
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

    # --- 3. The anime correspondence table ------------------------------------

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

    # --- 4. A pairing only another server made --------------------------------

    def _on_a_peers_word(self, entry) -> Match | None:
        """Offer the title another server paired with one of the entry's numbers.

        A peer's pairing is filed on its word alone, and the first to claim a
        number keeps it until a better source says otherwise — so it may be
        right, and is offered, but never ticked.
        """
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

    # --- 5. The title, asked of TMDB ------------------------------------------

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

        Certainty is what is left when there is nothing to say about a match:
        the kind the source gave, one title matching it exactly, and the year
        still on the question that found it. Anything worth writing on the
        review page is, by that measure, a reason not to tick the row.
        """
        note = _why(entry, results, found, is_movie=is_movie, exact=exact)
        if exact and not note and not _in_its_years(entry, results[0], is_movie):
            note = _("TMDB dates this title %(found)s, not %(year)s.") % {
                "found": _year_of(results[0]),
                "year": entry.year,
            }
        return self._catalogue(
            entry, results[0], is_movie, certain=not note and bool(entry.year), note=note
        )

    def _search(self, entry, is_movie) -> _Found | None:
        """Ask one catalogue for the title, narrowed by year, then widened."""
        try:
            results = _not_earlier(entry, self._ask(entry.title, entry.year, is_movie), is_movie)
            if not results and entry.year:
                # A film catalogued under the year it was finished rather than
                # released — or a series TMDB dates by its first season — is
                # found by the title alone, and judged on what comes back.
                widened = _not_earlier(entry, self._ask(entry.title, None, is_movie), is_movie)
                return _Found(widened[:CANDIDATES], False)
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


def _episode_match(entry, episode) -> Match:
    """Land a lone episode on its season, offset so the entry's one number is its place."""
    return Match(
        show=episode.season.show,
        season=episode.season,
        certain=True,
        episode_offset=max(episode.episode_number - entry.episode_numbers[0], 0),
    )


def _tmdb_number(ids) -> int | None:
    """Read TMDB's own number out of what a source handed over.

    A number rather than the text it arrived as, since that is what both
    catalogues here are keyed on. A source that wrote something else under that
    name is passed over rather than argued with: the ways below still run, and
    one of them will say what it found.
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


def _in_its_years(entry, result, is_movie) -> bool:
    """Whether a film's year is the source's, or as late as a release after a festival."""
    year = _year_of(result)
    if not (is_movie and entry.year and year):
        return True
    return entry.year <= year <= entry.year + YEARS_LATER


def _near_its_year(entry, result) -> bool:
    """Whether a title of the other kind is dated within a year of the source's."""
    year = _year_of(result)
    return not (entry.year and year) or abs(year - entry.year) <= YEARS_APART_ACROSS_KINDS
