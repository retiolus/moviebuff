"""Tie a show, season or episode a peer talks about to the one this server holds.

The TV analogue of :mod:`fedi.services.movies`. Two instances number their
catalogues their own way, so a mark travels with the one identity they can both
resolve — the show's TMDB id plus the season and episode numbers laid over it —
carried in a ``tv`` extension (ActivityStreams 2.0 Core §3.3), and a ``tag``
pointing at the subject's page for a server that knows nothing of shows.
"""

from __future__ import annotations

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

# The local shelf vocabulary is watching/watched; the wire's is progress/complete.
SHELF_STATE_TO_WIRE = {
    "wishlist": WIRE_WISHLIST,
    "watching": WIRE_PROGRESS,
    "watched": WIRE_COMPLETE,
    "dropped": WIRE_DROPPED,
}
WIRE_TO_SHELF_STATE = {wire: shelf for shelf, wire in SHELF_STATE_TO_WIRE.items()}

# What a card says a show is to whoever posted it, one word per wire state.
WIRE_STATE_DISPLAY = {
    WIRE_WISHLIST: "wishlist",
    WIRE_PROGRESS: "watching",
    WIRE_COMPLETE: "watched",
    WIRE_DROPPED: "dropped",
}


def _show_of(subject, level):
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
    show = _show_of(subject, level)
    identity = {"type": level, "tmdb_id": show.tmdb_id}
    if level == "season":
        identity["season_number"] = subject.season_number
    elif level == "episode":
        identity["season_number"] = subject.season.season_number
        identity["episode_number"] = subject.episode_number
    return identity


def tv_subject_label(subject, level) -> str:
    """Return a one-line name for the subject, the show's title first."""
    show = _show_of(subject, level)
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
