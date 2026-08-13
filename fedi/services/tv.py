"""Tie a show, season or episode a peer talks about to the one this server holds.

The TV analogue of :mod:`fedi.services.movies`. Two instances number their
catalogues their own way, so a mark travels with the one identity they can both
resolve — the show's TMDB id plus the season and episode numbers laid over it —
carried in a ``tv`` extension (ActivityStreams 2.0 Core §3.3), and a ``tag``
pointing at the subject's page for a server that knows nothing of shows.
"""

from __future__ import annotations

from django.utils.dateparse import parse_datetime

from fedi.services.movies import MAX_REVIEW_CHARS, rating_of, watched_date_of
from fedi.utils import absolute_url

AS2 = "https://www.w3.org/ns/activitystreams"

# The types NeoDB gives a series and its parts. Reused rather than minted, so the
# other federated catalogue can read them; NeoDB folds anime into these too.
TVSHOW_TYPE = "TVShow"
TVSEASON_TYPE = "TVSeason"
TVEPISODE_TYPE = "TVEpisode"
LEVEL_TYPES = {"show": TVSHOW_TYPE, "season": TVSEASON_TYPE, "episode": TVEPISODE_TYPE}
TYPE_LEVELS = {ap_type: level for level, ap_type in LEVEL_TYPES.items()}
TV_TAG_TYPES = frozenset(LEVEL_TYPES.values())

# What a TV note records, said outright beside the prose (AS2 §3.3): the wire
# spelling of a shelf state, so a peer need not read a sentence to know it.
WATCH_STATE_FIELD = "watchState"
WIRE_WISHLIST = "wishlist"
WIRE_PROGRESS = "progress"
WIRE_COMPLETE = "complete"
WIRE_DROPPED = "dropped"
WIRE_STATES = frozenset({WIRE_WISHLIST, WIRE_PROGRESS, WIRE_COMPLETE, WIRE_DROPPED})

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


def tv_identity(subject, level) -> dict:
    """Return the ``tv`` extension: the show's TMDB id and the numbers under it.

    A season or an episode has no identifier of its own that a peer would share;
    what both servers agree on is the show's TMDB id plus the season and episode
    numbers laid over it. This carries exactly that.
    """
    show = show_of(subject, level)
    identity = {"type": level, "tmdb_id": show.tmdb_id}
    if level == "season":
        identity["season_number"] = subject.season_number
    elif level == "episode":
        identity["season_number"] = subject.season.season_number
        identity["episode_number"] = subject.episode_number
    return identity


def tv_subject_label(subject, level) -> str:
    """Return a one-line name for the subject, the show's title first."""
    show = show_of(subject, level)
    if level == "show":
        return show.title
    if level == "season":
        name = subject.name or f"Season {subject.season_number}"
        return f"{show.title} — {name}"
    episode_tag = f"S{subject.season.season_number}E{subject.episode_number}"
    label = f"{show.title} {episode_tag}"
    return f"{label} — {subject.name}" if subject.name else label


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


# Where a show is catalogued outside the Fediverse, the way NeoDB spells it.
TV_TMDB_URL = "https://www.themoviedb.org/tv/{}"


def tv_ap_object(subject, level) -> dict:
    """Return the ActivityStreams representation of a subject this server holds.

    The TV analogue of :func:`fedi.services.movies.movie_ap_object`. A season or
    an episode names the show it is ``partOf`` and the numbers it sits at, so a
    peer can resolve it against its own catalogue; identity is the show's TMDB id,
    spelled the way NeoDB spells a movie's so the other catalogue can read it.
    """
    show = show_of(subject, level)
    subject_url = absolute_url(subject.get_absolute_url())
    external = []
    if show.tmdb_id is not None:
        external.append({"url": TV_TMDB_URL.format(show.tmdb_id)})

    obj = {
        "@context": [
            AS2,
            {
                "moviebuff": "https://moviebuff.social/ns#",
                "tmdb_id": "moviebuff:tmdb_id",
                "seasonNumber": "moviebuff:seasonNumber",
                "episodeNumber": "moviebuff:episodeNumber",
                "external_resources": "moviebuff:external_resources",
            },
        ],
        "id": subject_url,
        "url": subject_url,
        "type": LEVEL_TYPES[level],
        "name": tv_subject_label(subject, level),
        "external_resources": external,
    }
    summary = getattr(subject, "overview", "") or (show.overview if level == "show" else "")
    if summary:
        obj["summary"] = summary
    if show.tmdb_id is not None:
        obj["tmdb_id"] = show.tmdb_id
    poster = show.poster_url_card
    if poster:
        obj["image"] = {"type": "Image", "url": poster}
    if level == "season":
        obj["seasonNumber"] = subject.season_number
        obj["partOf"] = absolute_url(show.get_absolute_url())
    elif level == "episode":
        obj["seasonNumber"] = subject.season.season_number
        obj["episodeNumber"] = subject.episode_number
        obj["partOf"] = absolute_url(subject.season.get_absolute_url())
    return obj


# --- Reading a note back -----------------------------------------------------

_MODEL_LEVELS = {"TvShow": "show", "TvSeason": "season", "TvEpisode": "episode"}


def level_of(subject) -> str | None:
    """Return ``"show"``/``"season"``/``"episode"`` for a catalogue instance."""
    return _MODEL_LEVELS.get(type(subject).__name__)


def tv_reference(obj: dict) -> tuple[str, str]:
    """Return the address and name of the subject a note's ``tag`` points at."""
    for tag in obj.get("tag") or []:
        if isinstance(tag, dict) and tag.get("type") in TV_TAG_TYPES:
            href = tag.get("href")
            name = tag.get("name")
            return (
                href if isinstance(href, str) else "",
                name if isinstance(name, str) else "",
            )
    return "", ""


def is_tv_note(obj: dict) -> bool:
    """Whether a note is a TV mark — it names a TV subject one way or the other."""
    if isinstance(obj.get("tv"), dict):
        return True
    href, _ = tv_reference(obj)
    return bool(href)


def watch_state_of(obj: dict) -> str:
    """Return the wire ``watchState`` a note carries, if it is one we know."""
    state = obj.get(WATCH_STATE_FIELD)
    return state if isinstance(state, str) and state in WIRE_STATES else ""


def _local_by_identity(level, show_tmdb, season_number, episode_number):
    """Resolve a subject from the show's TMDB id and its numbers, local rows only."""
    from tv.models import TvEpisode, TvSeason, TvShow

    show = TvShow.objects.filter(tmdb_id=show_tmdb).first()
    if show is None:
        return None
    if level == "show":
        return show
    season = TvSeason.objects.filter(show=show, season_number=season_number).first()
    if level == "season":
        return season
    if season is None:
        return None
    return TvEpisode.objects.filter(season=season, episode_number=episode_number).first()


def _ensure_by_identity(level, show_tmdb, season_number, episode_number):
    """Resolve a subject by identity, ingesting from TMDB when it is unknown."""
    from tv.services import ensure_episode, ensure_season, ensure_show

    show = ensure_show(show_tmdb)
    if show is None:
        return None
    if level == "show":
        return show
    if level == "season":
        return ensure_season(show, season_number)
    return ensure_episode(show, season_number, episode_number)


def ensure_subject_from_note(obj: dict, *, allow_fetch: bool = False):
    """Return the local subject a note is about, the TV analogue of ``ensure_movie_from_note``.

    Identity travels in the ``tv`` extension — the show's TMDB id and the numbers
    under it — which resolves the same subject on any server. ``allow_fetch`` stays
    off for a page render, so drawing a card never turns into a TMDB call; ingestion
    turns it on to create a subject a peer named that this server has not seen.
    """
    from tv.utils_remote import local_tv_subject

    identity = obj.get("tv") if isinstance(obj.get("tv"), dict) else {}
    level = identity.get("type")
    show_tmdb = identity.get("tmdb_id")
    if level in ("show", "season", "episode") and show_tmdb is not None:
        resolver = _ensure_by_identity if allow_fetch else _local_by_identity
        subject = resolver(
            level, show_tmdb, identity.get("season_number"), identity.get("episode_number")
        )
        if subject is not None:
            return subject
    href, _ = tv_reference(obj)
    return local_tv_subject(href) if href else None


def upsert_remote_tv_review(remote_actor, obj: dict, *, allow_fetch: bool = True):
    """File a peer's TV mark under the local subject, or drop it if it says nothing.

    The TV analogue of :func:`fedi.services.movies.upsert_remote_review`. An edit
    reaches us as an ``Update`` naming the same note, so the row is replaced; an
    edit that empties the grade, the text and the standing leaves nothing worth
    showing, and the row goes with it. A note that is not a TV mark is left alone.
    """
    from tv.models import FediRemoteTvReview, subject_field

    ap_id = obj.get("id")
    if not isinstance(ap_id, str) or not ap_id or not is_tv_note(obj):
        return None

    subject = ensure_subject_from_note(obj, allow_fetch=allow_fetch)
    rating = rating_of(obj)
    review = obj.get("review")
    review = review.strip()[:MAX_REVIEW_CHARS] if isinstance(review, str) else ""
    wire_state = watch_state_of(obj)

    if subject is None or (rating is None and not review and not wire_state):
        FediRemoteTvReview.objects.filter(ap_id=ap_id).delete()
        return None

    url = obj.get("url")
    published = obj.get("published")
    defaults = {
        "remote_actor": remote_actor,
        "show": None,
        "season": None,
        "episode": None,
        "rating": rating,
        "review": review,
        "watch_state": wire_state,
        "watched_date": watched_date_of(obj),
        "published": parse_datetime(published) if isinstance(published, str) else None,
        "url": url if isinstance(url, str) else "",
    }
    defaults[subject_field(subject)] = subject
    remote_review, _ = FediRemoteTvReview.objects.update_or_create(
        ap_id=ap_id, defaults=defaults
    )
    return remote_review


def forget_remote_tv_review(object_id: str) -> int:
    """Drop the TV mark a peer deleted (ActivityPub §6.4)."""
    from tv.models import FediRemoteTvReview

    if not object_id:
        return 0
    removed, _ = FediRemoteTvReview.objects.filter(ap_id=object_id).delete()
    return removed
