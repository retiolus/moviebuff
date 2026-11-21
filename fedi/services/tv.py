"""Tie a show, season or episode a peer talks about to the one this server holds.

The TV analogue of :mod:`fedi.services.movies`. Two instances number their
catalogues their own way, so an entry travels with the one identity they can both
resolve — the show's TMDB id plus the season and episode numbers laid over it —
carried in a ``tv`` extension (ActivityStreams 2.0 Core §3.3), and a ``tag``
pointing at the subject's page for a server that knows nothing of shows.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from connectors.tmdb_connector import TmdbUnavailable
from fedi.audience import audience_of
from fedi.services.credits import credit_names
from fedi.services.movies import rating_of, review_of, watched_date_of
from fedi.services.pieces import (
    TV_CATEGORY,
    TVEPISODE_TYPE,
    TVSEASON_TYPE,
    TVSHOW_TYPE,
    WIRE_COMPLETE,
    WIRE_DROPPED,
    WIRE_PROGRESS,
    WIRE_STATES,
    WIRE_WISHLIST,
    as_int,
    catalogue_href,
    content_warning,
    external_urls,
    labelled,
    mark_in,
    tags_in,
    type_of,
)
from fedi.utils import absolute_url, actor_spellings, fetch_ap_object, peer_moment, same_actor
from fedi.utils_remote import peer_link
from moviebuff.catalogues import (
    CATALOGUES,
    SOURCE_PEER,
    TV,
    catalogue_urls,
    ids_in,
    source_rank,
    tmdb_episode_url,
    tmdb_season_url,
)
from moviebuff.logs import log_evt

if TYPE_CHECKING:
    from tv.models import TvEpisode, TvSeason, TvShow

AS2 = "https://www.w3.org/ns/activitystreams"

# The types a series and its parts wear on the wire, laid over the levels this
# app names them by. The names themselves are a catalogue's, not ours — see
# :mod:`fedi.services.pieces`, where both domains take them from.
LEVEL_TYPES = {"show": TVSHOW_TYPE, "season": TVSEASON_TYPE, "episode": TVEPISODE_TYPE}
TYPE_LEVELS = {ap_type: level for level, ap_type in LEVEL_TYPES.items()}
TV_TAG_TYPES = frozenset(LEVEL_TYPES.values())

# What a TV note records, said outright beside the prose (AS2 §3.3): the wire
# spelling of a shelf state, so a peer need not read a sentence to know it.
WATCH_STATE_FIELD = "watchState"

# Which episodes a sitting covered, said in the ``tv`` extension beside the
# identity. A shelf state says a season is under way and nothing more, so three
# evenings on one season used to reach a peer as three notes a reader could not
# tell apart. This is what tells them apart, and it is a field rather than a
# sentence because a card is drawn from fields.
WATCHED_EPISODES_FIELD = "watched"

# Where the season or series holding the subject stands, when the subject is an
# episode and its own standing therefore says nothing about the series a card
# puts its badge beside. See :func:`stands_of`.
STANDS_FIELD = "stands"

# What a note about a season or a series is, when it is not a viewing: a grade
# (``rating``) or words (``review``) given to something its author had already
# finished and said so. The ``Status`` piece still says "complete" for any
# catalogue that keeps a mark; this is what tells a MovieBuff reader the post is
# not a second finish. See :func:`rated_or_reviewed`.
POST_FIELD = "post"
RATING_POST = "rating"
REVIEW_POST = "review"

# Past this many separate stretches, what is being described is not a sitting.
# The field is then left off rather than cut short: a card reading half a run
# would state that half as the whole of it.
MAX_EPISODE_SPANS = 60

# How many stretches are spelled out before a run is said as a number instead.
# Read by every surface that says what a sitting was — this server's cards, a
# peer's, and the sentence the note publishes — so that the three agree.
SPELLED_OUT_SPANS = 3

# The catalogue's shelf words on the left, NeoDB's wire words on the right. This
# mapping is the only place the two vocabularies meet: a show is "watchlist" and
# "watched" in the database the way a film is, and becomes "wishlist"/"complete"
# only as it goes on the wire.
SHELF_STATE_TO_WIRE = {
    "watchlist": WIRE_WISHLIST,
    "watching": WIRE_PROGRESS,
    "watched": WIRE_COMPLETE,
    "dropped": WIRE_DROPPED,
}
WIRE_TO_SHELF_STATE = {wire: shelf for shelf, wire in SHELF_STATE_TO_WIRE.items()}

# What a card says a show is to whoever posted it, in the badge's own words: the
# wire spells the shelf "wishlist", the badge spells it "watchlist" the way a
# movie's does, so a show on the list gets the same badge a movie does.
WIRE_STATE_DISPLAY = {
    WIRE_WISHLIST: "watchlist",
    WIRE_PROGRESS: "watching",
    WIRE_COMPLETE: "watched",
    WIRE_DROPPED: "dropped",
}


def show_of(subject, level):
    """Return the show a subject belongs to, whatever level it is."""
    if level == "show":
        return subject
    if level == "season":
        return subject.show
    return subject.season.show


def tv_identity(subject, level, watched=(), stands="", post="") -> dict:
    """Return the ``tv`` extension: the show's TMDB id and the numbers under it.

    A season or an episode has no identifier of its own that a peer would share;
    what both servers agree on is the show's TMDB id plus the season and episode
    numbers laid over it. This carries exactly that.

    ``watched`` are the stretches of episodes a sitting covered, as
    :func:`episode_spans` compresses them. They are what the subject cannot say —
    an entry on season one says a season is under way, and every evening spent on
    it says the same — so they travel beside the identity.
    """
    show = show_of(subject, level)
    identity = {"type": level, "tmdb_id": show.tmdb_id}
    # Every id the show is catalogued under, beside the TMDB one that has always
    # travelled here. A peer holding the show under another catalogue's number —
    # an anime numbered on MyAnimeList and absent from TMDB, say — resolves it
    # from that instead, and a show with no TMDB id at all becomes nameable.
    # Carried only when it says something ``tmdb_id`` does not: the great
    # majority of shows are known by that alone, and repeating it would put a
    # second spelling of one number on every note for nothing.
    ids = show_ids(show)
    if set(ids) - {"tmdb"}:
        identity["ids"] = ids
    if level == "season":
        identity["season_number"] = subject.season_number
    elif level == "episode":
        identity["season_number"] = subject.season.season_number
        identity["episode_number"] = subject.episode_number
    # Never on an episode's own note: it is about that one episode, and a stretch
    # of one repeats what ``episode_number`` has already said.
    if watched and level != "episode":
        identity[WATCHED_EPISODES_FIELD] = list(watched)
    # Only there, though: at every other level the note's own ``watchState`` is
    # already about the thing a card names, and saying it twice invites the two
    # to disagree.
    if stands and level == "episode":
        identity[STANDS_FIELD] = stands
    if post in (RATING_POST, REVIEW_POST):
        identity[POST_FIELD] = post
    return identity


def rated_or_reviewed(obj: dict) -> str:
    """Return :data:`RATING_POST` or :data:`REVIEW_POST` for a note that is one, else ``""``.

    Remote data: only the two words this server writes are read, and only on a
    season, a series, or an episode graded within the evening it was watched in.
    """
    identity = obj.get("tv")
    if not isinstance(identity, dict) or identity.get("type") not in ("season", "show", "episode"):
        return ""
    said = identity.get(POST_FIELD)
    return said if said in (RATING_POST, REVIEW_POST) else ""


def episode_spans(episodes) -> list[dict]:
    """Compress ``(season, episode)`` numbers into the stretches they run in.

    How a run of episodes is written, here and on the wire: ten through nineteen
    is one stretch, ten and eleven then fifteen through nineteen is two. Numbers
    join only inside one season — season two's first episode follows season one's
    last in time and in nothing else.
    """
    numbered = sorted(
        {(season, number) for season, number in episodes if season is not None and number}
    )
    spans: list[dict] = []
    for season, number in numbered:
        running = spans[-1] if spans else None
        if running and running["season_number"] == season and running["last"] == number - 1:
            running["last"] = number
            continue
        spans.append({"season_number": season, "first": number, "last": number})
    return [] if len(spans) > MAX_EPISODE_SPANS else spans


def watched_spans_of(obj: dict) -> list[dict]:
    """Return the stretches of episodes a note says were watched in one sitting.

    Remote data, so read as remote data: anything that is not a run of whole
    numbers in the right order is dropped, and a list long enough to be somebody
    making a point is dropped whole rather than one entry at a time.
    """
    extension = obj.get("tv")
    if not isinstance(extension, dict):
        return []
    said = extension.get(WATCHED_EPISODES_FIELD)
    if not isinstance(said, list) or len(said) > MAX_EPISODE_SPANS:
        return []
    spans = []
    for item in said:
        if not isinstance(item, dict):
            continue
        season = as_int(item.get("season_number"))
        first, last = as_int(item.get("first")), as_int(item.get("last"))
        if season is None or first is None or last is None:
            continue
        if season < 0 or first < 1 or last < first:
            continue
        spans.append({"season_number": season, "first": first, "last": last})
    return spans


def episodes_in(spans) -> int:
    """How many episodes a run of stretches covers."""
    return sum(span["last"] - span["first"] + 1 for span in spans)


def episode_labels(spans) -> list[dict]:
    """Each stretch as the two ends a reader is given, and the shape it is read in.

    Always season and episode, never bare numbers. "Watched 6 and 7" is a
    sentence a reader cannot finish — of which season? — and the byline that
    carries it names the series and nothing else, so there is nowhere else on
    that line for the season to be said. The notation is the one the site already
    writes an episode in everywhere: S03E06.

    It is also the only spelling that survives a sitting crossing a season
    boundary, which bare numbers never could.

    One shape for a stretch, whatever its length. Two consecutive episodes used
    to be "6 and 7" and three or more "15 to 19", which is two rules to read
    where the numbers already say which it is.
    """
    labels = []
    for span in spans:
        first, last = span["first"], span["last"]
        labels.append(
            {
                "first": f"S{span['season_number']:02d}E{first:02d}",
                "last": f"E{last:02d}",
                "shape": "one" if last == first else "run",
            }
        )
    return labels


def episode_code(season_number, episode_number) -> str:
    """One episode in the notation the whole site writes an episode in.

    The season alone when that is all there is: a note from a peer may name the
    season and leave the episode out, and "S03" is still a thing a reader reads.
    """
    if season_number is None:
        return ""
    if not episode_number:
        return f"S{season_number:02d}"
    return f"S{season_number:02d}E{episode_number:02d}"


def stands_of(obj: dict) -> str:
    """Return where the season or series holding a note's subject stands.

    An episode is atomic: watched or not, and its ``watchState`` says so. What a
    card puts a badge on is not the episode, though — the title on a TV card is
    the series at every level — so "Watched" beside *Grand Blue Dreaming* reads
    as a series somebody finished rather than as one episode of it they saw.

    This is the standing of the thing the title names, carried beside the
    subject's own rather than in place of it, so a peer that ignores the field
    still reads a note that is true about its episode.
    """
    extension = obj.get("tv")
    if not isinstance(extension, dict):
        return ""
    said = extension.get(STANDS_FIELD)
    return said if said in WIRE_STATE_DISPLAY else ""


def tv_subject_label(subject, level) -> str:
    """Return a one-line name for the subject, the show's title first."""
    show = show_of(subject, level)
    if level == "show":
        return show.title
    if level == "season":
        name = subject.name or f"Season {subject.season_number}"
        return f"{show.title} — {name}"
    episode_tag = episode_code(subject.season.season_number, subject.episode_number)
    label = f"{show.title} {episode_tag}"
    return f"{label} — {subject.name}" if subject.name else label


def tv_spoiler_label(subject, level) -> str:
    """Name what a spoiler is about without the episode's own title.

    The warning a note is folded under is read before the note is opened, and
    an episode's title can give it away on its own.
    """
    if level == "episode":
        show = show_of(subject, level)
        return f"{show.title} {episode_code(subject.season.season_number, subject.episode_number)}"
    return tv_subject_label(subject, level)


def tv_subject_title(subject, level) -> str:
    """The subject's own title, as against the one-line name a reader is shown.

    A catalogue stores a title and composes the rest itself — it writes a season
    as "{show} Season {n}" and an episode as "{season} E{n}" from the numbers
    travelling beside the title. Handed the composite label instead, it composes
    on top of it: an episode already spelling out "One Piece S23E1156 — …" comes
    out with another "E1156" hung off the end. So the label goes on speaking for
    itself in ``name``, and this is what a catalogue is given to file.
    """
    if level == "show":
        return show_of(subject, level).title
    if level == "season":
        return subject.name or f"Season {subject.season_number}"
    return subject.name or f"Episode {subject.episode_number}"


def tv_tag(subject, level) -> dict:
    """Return the ``tag`` that points a note at the subject it is about.

    A server that knows nothing of shows still renders the note and drops this,
    which is the whole point of carrying it in ``tag``.
    """
    return {
        "type": LEVEL_TYPES[level],
        "href": absolute_url(subject.get_absolute_url()),
        "name": tv_subject_label(subject, level),
    }


def show_ids(show) -> dict:
    """Every catalogue id this server publishes for a show, the anchor first.

    The movie side's :func:`fedi.services.movies.movie_ids`, reading the anchor
    off the row and the rest out of the secondary table. Show level only: a
    season or an episode may carry ids of its own, but they are not what names
    the series a peer is talking about.
    """
    ids = {}
    if show.tmdb_id is not None:
        ids["tmdb"] = show.tmdb_id
    for external in sorted(show.external_ids.all(), key=lambda row: source_rank(row.source)):
        # Only a catalogue with an address: the rest are kept to recognise the
        # show by here, and are nobody else's business. And never a peer's word,
        # which is believed here but is not this server's to repeat: a catalogue
        # that files titles by these ids would take one peer's mistake for ours.
        if external.provider in CATALOGUES[TV] and external.source != SOURCE_PEER:
            ids.setdefault(external.provider, external.value)
    return ids


def tv_ap_object(subject, level) -> dict:
    """Return the ActivityStreams representation of a subject this server holds.

    The TV analogue of :func:`fedi.services.movies.movie_ap_object`. A season or
    an episode names the show it is ``partOf`` and the numbers it sits at, so a
    peer can resolve it against its own catalogue.

    Below the series, identity is the subject's own address at the catalogue, not
    the series' — a reader keeps an address only when it names the same kind of
    thing as the document carrying it, so a season offering the series' addresses
    alone offered nothing it could use. Several fields are written twice, once in
    this server's spelling and once in a catalogue's, because a catalogue copies
    what it recognises key by key and translates between no conventions: a name
    it does not know is a field it does not have.
    """
    show = show_of(subject, level)
    subject_url = absolute_url(subject.get_absolute_url())
    # The subject's own address first, then the series'. A catalogue peer keeps
    # whichever of them names the same kind of thing as this document and drops
    # the rest, so a season or an episode that carried only the series' addresses
    # had nothing left to be matched on — see :func:`~moviebuff.catalogues.tmdb_season_url`.
    external = [{"url": url} for url in _own_catalogue_urls(subject, level, show)]
    external += [{"url": url} for url in catalogue_urls(TV, _series_ids_legible_at(level, show))]

    obj = {
        "@context": [
            AS2,
            {
                "moviebuff": "https://moviebuff.social/ns#",
                "tmdb_id": "moviebuff:tmdb_id",
                "seasonNumber": "moviebuff:seasonNumber",
                "episodeNumber": "moviebuff:episodeNumber",
                "external_resources": "moviebuff:external_resources",
                "cover_image_url": "moviebuff:cover_image_url",
                "season_number": "moviebuff:season_number",
                "episode_number": "moviebuff:episode_number",
                "episode_count": "moviebuff:episode_count",
                "localized_title": "moviebuff:localized_title",
                "localized_description": "moviebuff:localized_description",
                "title": "moviebuff:title",
                "brief": "moviebuff:brief",
                "director": "moviebuff:director",
                "playwright": "moviebuff:playwright",
                "actor": "moviebuff:actor",
                "category": "moviebuff:category",
            },
        ],
        "id": subject_url,
        "url": subject_url,
        "type": LEVEL_TYPES[level],
        "category": TV_CATEGORY,
        "name": tv_subject_label(subject, level),
        "external_resources": external,
    }
    # The subject's own title, labelled with the language it is in — see
    # :func:`tv_subject_title` for why it is not the whole label. A catalogue
    # keeps no bare title, the field it copies being the labelled list and the
    # plain one left out of its copy list on purpose, so a subject it cannot
    # match against something it already holds was stored with no title at all.
    obj["localized_title"] = labelled(tv_subject_title(subject, level))
    # And once more unlabelled, because an episode is the one level whose reader
    # does not take the labelled list: it replaces its parent's list of fields to
    # copy rather than extending it, and asks for a plain ``title`` and ``brief``.
    # Harmless above — a series, a season and a film all ignore these two.
    obj["title"] = obj["localized_title"][0]["text"]
    summary = getattr(subject, "overview", "") or (show.overview if level == "show" else "")
    if summary:
        obj["summary"] = summary
        obj["localized_description"] = labelled(summary)
        obj["brief"] = summary
    if show.tmdb_id is not None:
        obj["tmdb_id"] = show.tmdb_id
    poster = show.poster_url_card
    if poster:
        # Both spellings, as a film's object carries both: an ActivityStreams
        # reader wants an ``Image`` object, a catalogue reads a bare address.
        obj["image"] = {"type": "Image", "url": poster}
        obj["cover_image_url"] = poster
    if level == "season":
        obj["seasonNumber"] = subject.season_number
        obj["partOf"] = absolute_url(show.get_absolute_url())
        if subject.episode_count:
            obj["episode_count"] = subject.episode_count
    elif level == "episode":
        obj["seasonNumber"] = subject.season.season_number
        obj["episodeNumber"] = subject.episode_number
        obj["partOf"] = absolute_url(subject.season.get_absolute_url())
    # The same numbers again, spelled the way a catalogue spells them. A peer
    # copies what it recognises key by key, without translating between the two
    # conventions, so a name it does not know is a field it does not have: a
    # season arriving with ``seasonNumber`` alone was stored with no number at
    # all. Both spellings, rather than theirs alone, because ours is what every
    # server already running this code reads.
    if "seasonNumber" in obj:
        obj["season_number"] = obj["seasonNumber"]
    if "episodeNumber" in obj:
        obj["episode_number"] = obj["episodeNumber"]
    # An episode's reader copies no people, whatever the document carries.
    if level != "episode":
        obj.update(credit_names(subject, series=level == "show"))
    return obj


def _series_ids_legible_at(level, show) -> dict:
    """The series' catalogue ids, less any a reader would take for the subject's own.

    IMDb numbers a series and an episode in one sequence and its addresses look
    the same either way, so nothing in one says which it is. A catalogue that
    accepts an IMDb address on an episode's document — and one does — files that
    episode under the series' number. Every episode of the series carries the
    same number, so they collapse onto whichever arrived first; and IMDb outranks
    the episode's own address when that catalogue picks which id speaks for a
    thing, so the mistake wins instead of being corrected by the right one
    travelling beside it.

    A season keeps IMDb: no catalogue mistakes an IMDb address for a season, and
    the series' ids are exactly what tells a peer which series it belongs to.

    Wikidata's item is another matter, at both levels. One catalogue accepts it
    on a season's document and on an episode's, and ranks it with IMDb among the
    ids that speak for a thing — so the series' item there would file every
    season, or every episode, as the series itself.
    """
    ids = show_ids(show)
    if level == "show":
        return ids
    hidden = {"wikidata", "imdb"} if level == "episode" else {"wikidata"}
    return {provider: value for provider, value in ids.items() if provider not in hidden}


def _own_catalogue_urls(subject, level, show) -> list[str]:
    """The addresses naming this very subject, as against the series it sits in.

    Only TMDB answers below the series, and only when the show is catalogued
    there. A show has no address of its own to add here: the series' addresses
    already name it, which is why one has always been matched and a season never.
    """
    if level == "season":
        url = tmdb_season_url(show.tmdb_id, subject.season_number)
    elif level == "episode":
        url = tmdb_episode_url(show.tmdb_id, subject.season.season_number, subject.episode_number)
    else:
        return []
    return [url] if url else []


# --- Reading a note back -----------------------------------------------------

_MODEL_LEVELS = {"TvShow": "show", "TvSeason": "season", "TvEpisode": "episode"}


def level_of(subject) -> str | None:
    """Return ``"show"``/``"season"``/``"episode"`` for a catalogue instance."""
    return _MODEL_LEVELS.get(type(subject).__name__)


def tv_reference(obj: dict) -> tuple[str, str]:
    """Return the address and name of the subject a note's ``tag`` points at."""
    for tag in tags_in(obj):
        if type_of(tag) in TV_TAG_TYPES:
            href = tag.get("href")
            name = tag.get("name")
            return (
                href if isinstance(href, str) else "",
                name if isinstance(name, str) else "",
            )
    return "", ""


def _tagged_level(obj: dict) -> str:
    """Return the level of the TV subject a note's ``tag`` names, or ``""``."""
    for tag in tags_in(obj):
        if type_of(tag) in TV_TAG_TYPES:
            return TYPE_LEVELS[type_of(tag)]
    return ""


def is_tv_note(obj: dict) -> bool:
    """Whether a note is a TV entry — it names a TV subject one way or the other."""
    if isinstance(obj.get("tv"), dict):
        return True
    href, _ = tv_reference(obj)
    return bool(href)


def note_subject(obj: dict) -> dict:
    """Return what a TV note says it is about, read off the note and nothing else.

    What a card falls back to for a show this server does not hold: the note
    names the level and the numbers under it, so a season somebody watched is
    still drawn as a season rather than as a title of no particular kind. The
    ``tv`` extension is read first and the ``tag`` after it, because a peer that
    dropped the extension still had to point at something.
    """
    identity = obj.get("tv")
    if not isinstance(identity, dict):
        identity = {}
    level = identity.get("type")
    if not isinstance(level, str) or level not in LEVEL_TYPES:
        level = ""
        for tag in tags_in(obj):
            if type_of(tag) in TV_TAG_TYPES:
                level = TYPE_LEVELS[tag["type"]]
                break
    return {
        "level": level,
        "season_number": as_int(identity.get("season_number")),
        "episode_number": as_int(identity.get("episode_number")),
    }


def watch_state_of(obj: dict) -> str:
    """Return the wire ``watchState`` a note carries, if it is one we know.

    A catalogue peer says the same thing in a ``Status`` piece rather than in a
    field of ours, and the two say it in the same four words — so a show a peer
    means to watch lands on the shelf they put it on either way.
    """
    state = obj.get(WATCH_STATE_FIELD)
    if isinstance(state, str) and state in WIRE_STATES:
        return state
    return mark_in(obj).status


def _show_ids_in(identity: dict) -> dict:
    """Return the ids an identity names its show by, the anchor first.

    ``tmdb_id`` has always travelled on its own and still wins, so a note written
    by a server that predates the ``ids`` bag resolves exactly as it used to.
    """
    ids = {}
    tmdb_id = as_int(identity.get("tmdb_id"))
    if tmdb_id is not None:
        ids["tmdb"] = tmdb_id
    carried = identity.get("ids")
    if isinstance(carried, dict):
        for provider, value in carried.items():
            if provider in CATALOGUES[TV] and value not in (None, ""):
                ids.setdefault(provider, value)
    return ids


def _show_named_by(ids: dict, *, allow_fetch: bool):
    """Return the show ``ids`` names, trying the surest id first.

    Only a show counts. The bag is the show's own ids, but a peer is free to send
    anything, and a secondary id bound here to a season would otherwise have the
    season stand in for the series the numbers are then laid over.

    Fetching is TMDB only: it is the one catalogue this server knows how to read
    a show out of, so an unknown show named by another id stays unknown rather
    than being invented from its number. Raises :class:`TmdbUnavailable` when
    TMDB could not say.
    """
    from tv.models import TvShow
    from tv.selectors import resolve_subject

    for provider in CATALOGUES[TV]:
        value = ids.get(provider)
        if value is None:
            continue
        found = resolve_subject(provider, value)
        if isinstance(found, TvShow):
            return found
    if allow_fetch and ids.get("tmdb") is not None:
        from tv.services.catalogue import ensure_show, ingesting_connector

        return ensure_show(as_int(ids["tmdb"]), connector=ingesting_connector())
    return None


def _under(show, level, season_number, episode_number, *, allow_fetch):
    """Return the subject sitting at those numbers under ``show``.

    ``None`` when the numbers do not say which subject that is. A document naming
    a season without saying which one names no season at all — and the series is
    not a fair answer, since filing a season's entry against the whole series says
    something the member did not. Guarded here rather than at each caller because
    the fetching branch does not merely fail on a missing number: it goes on to
    create the row, where the column refuses it and the request dies with an
    IntegrityError. Reachable from outside — a link pasted into the search box is
    resolved through this — so it was a 500 on any season page served by a peer
    that spells the number some other way, or does not carry it at all.

    What is held answers for itself when TMDB cannot; anything else raises
    :class:`TmdbUnavailable`.
    """
    from tv.models import TvEpisode, TvSeason

    if level == "show":
        return show
    if season_number is None or (level == "episode" and episode_number is None):
        return None
    held = TvSeason.objects.filter(show=show, season_number=season_number).first()
    if level == "episode" and held is not None:
        held = TvEpisode.objects.filter(season=held, episode_number=episode_number).first()
    if not allow_fetch:
        return held
    from tv.services.catalogue import ensure_episode, ensure_season, ingesting_connector

    connector = ingesting_connector()
    try:
        if level == "season":
            return ensure_season(show, season_number, connector=connector)
        return ensure_episode(show, season_number, episode_number, connector=connector)
    except TmdbUnavailable:
        if held is None:
            raise
        return held


def remember_tv_alias(subject, url: str) -> None:
    """Record that ``url`` names ``subject``, so it resolves without asking again."""
    from tv.models import TvAlias, subject_field
    from tv.utils_remote import local_tv_subject

    if not url or subject is None or local_tv_subject(url) is not None:
        return
    TvAlias.objects.get_or_create(url=url, defaults={subject_field(subject): subject})


def subject_from_reference(
    href: str, *, allow_fetch: bool, named_from: str = ""
) -> TvShow | TvSeason | TvEpisode | None:
    """Return the subject a peer's address names, fetching it only when allowed.

    The TV analogue of :func:`fedi.services.movies.movie_from_reference`: this
    server's own page, then an address already paired with a subject, and only
    then the network — and the network only while ingesting, never while
    drawing a page.
    """
    from tv.models import TvAlias
    from tv.utils_remote import local_tv_subject

    if not href:
        return None
    subject = local_tv_subject(href)
    if subject is not None:
        return subject
    alias = TvAlias.objects.filter(url=href).first()
    if alias is not None:
        return alias.subject
    if not allow_fetch:
        return None
    data = fetch_ap_object(href, raise_unavailable=True, named_from=named_from)
    if not isinstance(data, dict) or data.get("id") != href:
        # A document is only allowed to speak for the address it was fetched from.
        return None
    return subject_from_catalogue_object(data)


def subject_from_catalogue_object(data: dict):
    """Return the local subject a catalogue's own document describes.

    A catalogue publishes the series' TMDB address among the work's other
    addresses — a season's names the show and the season in one — which is the
    same identity a MovieBuff note carries in its ``tv`` extension, spelled as
    an address instead. What is read from it is the show and the numbers under
    it; the catalogue's own numbering of its seasons means nothing here.

    An episode is left unresolved: its document names no series, only the season
    above it by an identifier of the peer's own, and a catalogue that refuses an
    episode entry on the way in is not sending many on the way out. Raises
    :class:`TmdbUnavailable` when the answer waits on a TMDB that could not give it.
    """
    level = TYPE_LEVELS.get(type_of(data))
    if level not in ("show", "season"):
        return None
    ids = {
        provider: value
        for provider, value in ids_in(TV, external_urls(data)).items()
        # A season's own IMDb number is the season's, not the series'; the TMDB
        # address names the series even when it points at one of its seasons.
        if level == "show" or provider == "tmdb"
    }
    if not ids:
        return None
    show = _show_named_by(ids, allow_fetch=True)
    if show is None:
        return None
    return _under(show, level, as_int(data.get("season_number")), None, allow_fetch=True)


def ensure_subject_from_note(obj: dict, *, allow_fetch: bool = False):
    """Return the local subject a note is about, the TV analogue of ``ensure_movie_from_note``.

    Identity travels in the ``tv`` extension — the ids the show is catalogued
    under, and the season and episode numbers laid over it — which resolves the
    same subject on any server. Every id is tried, so two servers agree on a show
    neither could have named through TMDB alone.

    ``allow_fetch`` stays off for a page render, so drawing a card never turns
    into a TMDB call; ingestion turns it on to create a subject a peer named that
    this server has not seen, and it alone can raise one of
    :data:`~fedi.services.movies.TITLE_UNANSWERED`.
    """

    identity = obj.get("tv") if isinstance(obj.get("tv"), dict) else {}
    level = identity.get("type")
    if level in ("show", "season", "episode"):
        show = _show_named_by(_show_ids_in(identity), allow_fetch=allow_fetch)
        if show is not None:
            subject = _under(
                show,
                level,
                as_int(identity.get("season_number")),
                as_int(identity.get("episode_number")),
                allow_fetch=allow_fetch,
            )
            if subject is not None:
                return subject
    if level == "episode" and _tagged_level(obj) != "episode":
        # An episode this server cannot place. Its note is tagged with the
        # season, for a catalogue that files no episode to file it there; read
        # as the season, it would say the whole season was watched.
        return None
    href, _ = tv_reference(obj)
    if not href and not catalogue_href(obj):
        # A note that puts no work in ``tag`` may still name one in its pieces.
        href = mark_in(obj).work
    subject = subject_from_reference(href, allow_fetch=allow_fetch, named_from=obj.get("id"))
    if subject is not None:
        remember_tv_alias(subject, href)
    return subject


def upsert_remote_tv_review(remote_actor, obj: dict, *, allow_fetch: bool = True):
    """File a peer's TV entry under the local subject, or drop it if it says nothing.

    The TV analogue of :func:`fedi.services.movies.upsert_remote_review`. An edit
    reaches us as an ``Update`` naming the same note, so the row is replaced; an
    edit that empties the grade, the text and the standing leaves nothing worth
    showing, and the row goes with it. A note that is not a TV entry is left alone.
    Raises one of :data:`~fedi.services.movies.TITLE_UNANSWERED`, touching nothing,
    when the subject waits on a TMDB or a server that could not answer.
    """
    from tv.models import FediRemoteTvReview, subject_field

    ap_id = obj.get("id")
    if not isinstance(ap_id, str) or not ap_id or not is_tv_note(obj):
        return None
    held = FediRemoteTvReview.objects.filter(ap_id=ap_id).values_list("remote_actor_id", flat=True)
    if held and not same_actor(held[0], remote_actor.id):
        # Somebody else's entry: a post naming its address is not an edit of it.
        log_evt("remote.review.not_theirs", remote_actor=remote_actor.id, ap_id=ap_id)
        return None

    subject = ensure_subject_from_note(obj, allow_fetch=allow_fetch)
    if subject is None and not allow_fetch:
        # Nobody was asked, which says nothing about what the note names.
        return None
    rating = rating_of(obj)
    review = review_of(obj)
    wire_state = watch_state_of(obj)

    if subject is None or (rating is None and not review and not wire_state):
        FediRemoteTvReview.objects.filter(
            ap_id=ap_id, remote_actor_id__in=actor_spellings(remote_actor.id)
        ).delete()
        return None

    url = obj.get("url")
    defaults = {
        "remote_actor": remote_actor,
        "show": None,
        "season": None,
        "episode": None,
        "rating": rating,
        "review": review,
        "warning": content_warning(obj),
        "watch_state": wire_state,
        # Where the series stands, when the note says it — kept beside the
        # subject's own standing rather than in place of it, so an episode's entry
        # still reads as an episode watched while saying what the series is
        # doing. See :func:`stands_of`.
        "stands": stands_of(obj),
        "watched_date": watched_date_of(obj),
        "published": peer_moment(obj.get("published")),
        "url": peer_link(url),
        "audience": audience_of({"object": obj}),
    }
    defaults[subject_field(subject)] = subject
    remote_review, _ = FediRemoteTvReview.objects.update_or_create(ap_id=ap_id, defaults=defaults)
    return remote_review


def forget_remote_tv_review(remote_actor_id: str, object_id: str) -> int:
    """Drop the TV entry a peer deleted (ActivityPub §6.4), if the sender wrote it."""
    from tv.models import FediRemoteTvReview

    if not object_id:
        return 0
    removed, _ = FediRemoteTvReview.objects.filter(
        remote_actor_id__in=actor_spellings(remote_actor_id), ap_id=object_id
    ).delete()
    return removed
