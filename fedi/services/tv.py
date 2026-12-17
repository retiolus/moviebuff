"""Tie a show, season or episode a peer talks about to the one this server holds.

Identity is the show's TMDB id plus season and episode numbers, in the ``tv`` extension.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from connectors.tmdb_connector import TmdbUnavailable
from fedi.audience import audience_of
from fedi.services.credits import credit_names
from fedi.services.languages import language_of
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
    tmdb_season_number,
    tmdb_season_url,
)
from moviebuff.logs import log_evt

if TYPE_CHECKING:
    from tv.models import TvEpisode, TvSeason, TvShow

AS2 = "https://www.w3.org/ns/activitystreams"

# The wire types of a series and its parts; the names are a catalogue's
# (:mod:`fedi.services.pieces`).
LEVEL_TYPES = {"show": TVSHOW_TYPE, "season": TVSEASON_TYPE, "episode": TVEPISODE_TYPE}
TYPE_LEVELS = {ap_type: level for level, ap_type in LEVEL_TYPES.items()}
TV_TAG_TYPES = frozenset(LEVEL_TYPES.values())

# What a TV note records, said outright beside the prose (AS2 §3.3): the wire spelling of a
# shelf state, so a peer need not read a sentence to know it.
WATCH_STATE_FIELD = "watchState"

# Episodes a sitting covered, beside the identity: a shelf state cannot tell three evenings on
# a season apart.
WATCHED_EPISODES_FIELD = "watched"

# Where the series stands, when the subject is an episode whose own standing says nothing about
# it. See :func:`stands_of`.
STANDS_FIELD = "stands"

# A grade (``rating``) or words (``review``) on something already finished: tells a MovieBuff
# reader it is not a second finish.
POST_FIELD = "post"
RATING_POST = "rating"
REVIEW_POST = "review"

# Past this many stretches it is not a sitting: the field is left off, not cut short, or a card
# would state half a run as the whole.
MAX_EPISODE_SPANS = 60

# Stretches spelled out before a run is said as a number; shared by cards, peers and the
# published sentence.
SPELLED_OUT_SPANS = 3

# Catalogue shelf words to NeoDB wire words: the only place they meet ("wishlist"/"complete"
# exist only on the wire).
SHELF_STATE_TO_WIRE = {
    "watchlist": WIRE_WISHLIST,
    "watching": WIRE_PROGRESS,
    "watched": WIRE_COMPLETE,
    "dropped": WIRE_DROPPED,
}
WIRE_TO_SHELF_STATE = {wire: shelf for shelf, wire in SHELF_STATE_TO_WIRE.items()}

# What a card says a show is to its poster, in the badge's words: the wire's "wishlist" is
# badged "watchlist" as a movie's is.
WIRE_STATE_DISPLAY = {
    WIRE_WISHLIST: "watchlist",
    WIRE_PROGRESS: "watching",
    WIRE_COMPLETE: "watched",
    WIRE_DROPPED: "dropped",
}


def show_of(subject, level):
    if level == "show":
        return subject
    if level == "season":
        return subject.show
    return subject.season.show


def tv_identity(subject, level, watched=(), stands="", post="") -> dict:
    """Return the ``tv`` extension: the show's TMDB id and the numbers under it.

    ``watched`` are the stretches a sitting covered (:func:`episode_spans`).
    """
    show = show_of(subject, level)
    identity = {"type": level, "tmdb_id": show.tmdb_id}
    # Every id the show is catalogued under, beside TMDB's (an anime absent from TMDB is
    # nameable); only when it adds to ``tmdb_id``.
    ids = show_ids(show)
    if set(ids) - {"tmdb"}:
        identity["ids"] = ids
    if level == "season":
        identity["season_number"] = subject.season_number
    elif level == "episode":
        identity["season_number"] = subject.season.season_number
        identity["episode_number"] = subject.episode_number
    # Never on an episode's own note: it is about that one episode, and a stretch of one
    # repeats what ``episode_number`` has already said.
    if watched and level != "episode":
        identity[WATCHED_EPISODES_FIELD] = list(watched)
    # Only there: elsewhere the note's own ``watchState`` is about the thing a card names, and
    # twice invites disagreement.
    if stands and level == "episode":
        identity[STANDS_FIELD] = stands
    if post in (RATING_POST, REVIEW_POST):
        identity[POST_FIELD] = post
    return identity


def rated_or_reviewed(obj: dict) -> str:
    """Return :data:`RATING_POST` or :data:`REVIEW_POST` for a note that is one, else ``""``.

    Remote data: only our two words, on a season, series or episode graded when watched.
    """
    identity = obj.get("tv")
    if not isinstance(identity, dict) or identity.get("type") not in ("season", "show", "episode"):
        return ""
    said = identity.get(POST_FIELD)
    return said if said in (RATING_POST, REVIEW_POST) else ""


def episode_spans(episodes) -> list[dict]:
    """Compress ``(season, episode)`` numbers into the stretches they run in; none spans a
    season.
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

    Remote data: anything but a run of whole numbers in order is dropped.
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
    return sum(span["last"] - span["first"] + 1 for span in spans)


def episode_labels(spans) -> list[dict]:
    """Each stretch as the two ends a reader is given: always season and episode (S03E06).

    Bare numbers cannot cross a season boundary and the byline names only the series.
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

    The season alone when that is all there is: a peer may leave the episode out.
    """
    if season_number is None:
        return ""
    if not episode_number:
        return f"S{season_number:02d}"
    return f"S{season_number:02d}E{episode_number:02d}"


def names_only_the_number(name: str, number) -> bool:
    """Whether an episode's name is only the placeholder for its number ("Episode 8", "E8").

    Read off the string, not a word list: the catalogue answers in the reader's language.
    """
    if not name or not number:
        return False
    written = re.findall(r"\d+", name)
    if len(written) != 1 or int(written[0]) != int(number):
        return False
    return len(re.findall(r"\w+", re.sub(r"\d+", " ", name))) <= 1


def stands_of(obj: dict) -> str:
    """Return where the season or series holding a note's subject stands.

    A card's title is the series at every level: "Watched" beside it reads as finished.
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

    The warning is read before the note is opened, and an episode's title can give it away.
    """
    if level == "episode":
        show = show_of(subject, level)
        return f"{show.title} {episode_code(subject.season.season_number, subject.episode_number)}"
    return tv_subject_label(subject, level)


def tv_subject_title(subject, level) -> str:
    """The subject's own title, as against the one-line name a reader is shown.

    A catalogue composes "{show} Season {n}" itself: given the label it doubles the number.
    """
    if level == "show":
        return show_of(subject, level).title
    if level == "season":
        return subject.name or f"Season {subject.season_number}"
    return subject.name or f"Episode {subject.episode_number}"


def tv_tag(subject, level) -> dict:
    """Return the ``tag`` that points a note at the subject it is about.

    A server that knows nothing of shows renders the note and drops this.
    """
    return {
        "type": LEVEL_TYPES[level],
        "href": absolute_url(subject.get_absolute_url()),
        "name": tv_subject_label(subject, level),
    }


def show_ids(show) -> dict:
    """Every catalogue id this server publishes for a show, the anchor first.

    The TV side of :func:`fedi.services.movies.movie_ids`; show level only.
    """
    ids = {}
    if show.tmdb_id is not None:
        ids["tmdb"] = show.tmdb_id
    for external in sorted(show.external_ids.all(), key=lambda row: source_rank(row.source)):
        # Only a catalogue with an address, and never a peer's word: believing it is not
        # repeating it.
        if external.provider in CATALOGUES[TV] and external.source != SOURCE_PEER:
            ids.setdefault(external.provider, external.value)
    return ids


def tv_ap_object(subject, level) -> dict:
    """Return the ActivityStreams representation of a subject this server holds.

    Fields are written twice, ours and a catalogue's, which copies key by key.
    """
    show = show_of(subject, level)
    subject_url = absolute_url(subject.get_absolute_url())
    # The subject's own address first, then the series': a catalogue peer keeps only addresses
    # of the same kind as this document (see :func:`~moviebuff.catalogues.tmdb_season_url`).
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
    # The subject's own title, labelled with its language (see :func:`tv_subject_title`): a
    # catalogue keeps no bare title, so a subject it cannot match was stored with none.
    obj["localized_title"] = labelled(tv_subject_title(subject, level))
    # And once unlabelled: an episode's reader replaces its parent's field list and asks for a
    # plain ``title`` and ``brief``; series, season and film ignore these.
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
        # Both spellings, as a film's object carries both: an ActivityStreams reader wants an
        # ``Image`` object, a catalogue reads a bare address.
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
    # The numbers as a catalogue spells them (it copies known keys only, so ``seasonNumber``
    # alone was stored with none); ours stays for existing servers.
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

    IMDb numbers series and episode in one sequence; Wikidata's item is dropped at both levels.
    """
    ids = show_ids(show)
    if level == "show":
        return ids
    hidden = {"wikidata", "imdb"} if level == "episode" else {"wikidata"}
    return {provider: value for provider, value in ids.items() if provider not in hidden}


def _own_catalogue_urls(subject, level, show) -> list[str]:
    """The addresses naming this very subject, as against the series it sits in.

    Only TMDB answers below the series, and only when the show is catalogued there.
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

    The ``tv`` extension first, then ``tag`` for a peer that dropped it.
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

    A catalogue peer says it in a ``Status`` piece in the same four words.
    """
    state = obj.get(WATCH_STATE_FIELD)
    if isinstance(state, str) and state in WIRE_STATES:
        return state
    return mark_in(obj).status


def _show_ids_in(identity: dict) -> dict:
    """Return the ids an identity names its show by, the anchor first.

    ``tmdb_id`` still wins, so a note predating the ``ids`` bag resolves as before.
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

    Only a show counts; fetching is TMDB only. Raises :class:`TmdbUnavailable`.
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

    ``None`` when the numbers do not say which (creating the row would hit an IntegrityError).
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
    """Return the subject a peer's address names, fetching it only while ingesting.

    The TV analogue of :func:`fedi.services.movies.movie_from_reference`.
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

    An episode is left unresolved: its document names only its season.
    """
    level = TYPE_LEVELS.get(type_of(data))
    if level not in ("show", "season"):
        return None
    ids = {
        provider: value
        for provider, value in ids_in(TV, external_urls(data)).items()
        # A season's own IMDb number is the season's, not the series'; the TMDB address names
        # the series even when it points at one of its seasons.
        if level == "show" or provider == "tmdb"
    }
    if not ids:
        return None
    show = _show_named_by(ids, allow_fetch=True)
    if show is None:
        return None
    season_number = as_int(data.get("season_number"))
    if season_number is None:
        # NeoDB's Skybridge names a season only by its TMDB address.
        season_number = tmdb_season_number(show.tmdb_id, external_urls(data))
    return _under(show, level, season_number, None, allow_fetch=True)


def ensure_subject_from_note(obj: dict, *, allow_fetch: bool = False):
    """Return the local subject a note is about, the TV analogue of ``ensure_movie_from_note``.

    ``allow_fetch`` is off for a page render; only ingestion can raise TITLE_UNANSWERED.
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
        # An episode not placed here is tagged with its season for a catalogue filing no
        # episode; read as the season, it would say the whole season was watched.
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

    An ``Update`` replaces the row; emptying grade, text and standing deletes it.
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
        "language": language_of(obj) if review else "",
        "warning": content_warning(obj),
        "watch_state": wire_state,
        # Where the series stands, beside the subject's own standing so an episode's entry
        # still reads as an episode watched. See :func:`stands_of`.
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
    from fedi.models import note_spellings
    from tv.models import FediRemoteTvReview

    if not object_id:
        return 0
    removed, _ = FediRemoteTvReview.objects.filter(
        remote_actor_id__in=actor_spellings(remote_actor_id), ap_id__in=note_spellings(object_id)
    ).delete()
    return removed
