"""What a peer's account has seen and means to see, drawn as a member's is.

A peer keeps no shelves on this server. What this server holds is the entries
their account published — one note each — and a shelf is what those entries come
to: the last entry about a title says where the title stands now, and the days
the entries name say when it was seen. Read that way, an account on another server
is read exactly like an account on this one, which is the whole point: the same
grid, the same orderings, the same way of narrowing it down.

Nothing here opens a payload. Which title an entry is about, where it stands and
what it was graded were all worked out as the entry arrived and written on the
row — see :mod:`fedi.services.remote_sync` — because a shelf is a page of
titles, and finding them any other way would mean reading a whole account to
draw a screenful of it.
"""

from __future__ import annotations

from operator import itemgetter

from django.db.models import F
from django.db.models.functions import Coalesce

from moviebuff.shelves import (
    WATCHED,
    WATCHING,
    WATCHLIST,
    movie_card,
    show_card,
    show_length,
)
from movies.models import Movie
from tv.models import TvShow
from tv.selectors import episode_totals, remote_ratings

from .audience import PUBLIC_AUDIENCE
from .models import FediRemoteActivity
from .selectors import newest_per_note
from .services.accounts import without_removed
from .services.pieces import as_int, list_envelope_in
from .utils_remote import local_movie, local_movie_id, local_movie_id_in


def title_named_by(obj):
    """Return ``(movie, show)`` for the title an entry is about, or ``(None, None)``.

    Looked up, never created: this runs as an entry is stored, and an entry is not a
    reason to invent a catalogue row. Identity first — the ``movie`` and ``tv``
    extensions a MovieBuff note carries — and failing that the address the note
    links back to, which is all an older note about one of our films ever had.

    A post carrying a list is about none of the titles it holds, and its
    description is free to link one of ours.
    """
    if list_envelope_in(obj):
        return None, None
    show_id = _tmdb_id_in(obj.get("tv"))
    if show_id is not None:
        return None, TvShow.objects.filter(tmdb_id=show_id).first()
    movie_id = _tmdb_id_in(obj.get("movie"))
    if movie_id is not None:
        return Movie.objects.filter(tmdb_id=movie_id).first(), None
    ours = local_movie_id_in(obj.get("content")) or local_movie_id(obj.get("url"))
    # Through ``local_movie``, so that an entry stored against a film since merged
    # into another finds the survivor when it is stored again rather than losing
    # its title — this runs on every save, and an edit is a save.
    return local_movie(ours), None


def _tmdb_id_in(extension) -> int | None:
    return as_int(extension.get("tmdb_id")) if isinstance(extension, dict) else None


def peer_shelves(remote_actor, audiences=(PUBLIC_AUDIENCE,)):
    """Return a peer's three shelves, read in one pass over their entries.

    Only the notes that put a title on a shelf are read — a reply, or anything
    this server could not classify, is not a shelf entry — and which shelf that
    is was settled when the note arrived. Only the entries written for one of
    ``audiences`` count: a title logged for the peer's followers is on no shelf
    a stranger is shown.
    """
    standing = {}
    # Oldest first, so the last thing a peer said about a title is what stands:
    # a film wished for and then watched has left the watchlist.
    for entry in _entries(remote_actor, audiences):
        held = (entry["movie_id"], entry["show_id"])
        current = standing.setdefault(held, {"when": None, "rating": None, "shelf": ""})
        current["shelf"] = entry["action"]
        if entry["rating"] is not None:
            current["rating"] = entry["rating"]
        # The latest day any of a title's entries names, so a show a peer marked
        # watched years ago rises again the moment they log an episode of it.
        if current["when"] is None or entry["at"] > current["when"]:
            current["when"] = entry["at"]
    return _cards(standing, remote_actor)


def _entries(remote_actor, audiences):
    """Return one row per entry the peer posted about a title this server holds."""
    rows = (
        newest_per_note(
            without_removed(
                FediRemoteActivity.objects.filter(
                    remote_actor=remote_actor,
                    type__in=["Create", "Update"],
                    payload__object__type="Note",
                )
            )
        )
        .filter(audience__in=audiences, action__in=[WATCHED, WATCHING, WATCHLIST])
        .exclude(movie__isnull=True, show__isnull=True)
    )
    return (
        rows
        # An entry that names no day of its own stands when it was posted, and
        # failing that where it reached us — the closest this server can get to
        # when it happened.
        .annotate(at=Coalesce("marked_at", F("published_at"), F("created_at")))
        .order_by("at", "pk")
        .values("movie_id", "show_id", "action", "rating", "at")
    )


def _cards(standing, remote_actor=None):
    """Turn what each title stands at into the card its shelf draws it as."""
    movies = Movie.objects.in_bulk([movie for movie, _show in standing if movie])
    shows = TvShow.objects.in_bulk([show for _movie, show in standing if show])
    lengths = episode_totals(list(shows))
    # A series' grade is folded up the tree it was said about, the same fold the
    # series page uses — see tv.selectors.remote_ratings. Falling back to what the
    # entries came to keeps a peer whose reviews this server never filed on the
    # shelf, rather than blanking a grade it can still see.
    folded = remote_ratings(remote_actor, list(shows)) if remote_actor and shows else {}

    shelves = {WATCHING: [], WATCHED: [], WATCHLIST: []}
    for (movie_id, show_id), current in standing.items():
        if show_id:
            show = shows[show_id]
            card = show_card(
                show,
                current["when"],
                rating=folded.get(show_id, current["rating"]),
                minutes=show_length(show, lengths.get(show_id)),
            )
        else:
            card = movie_card(movies[movie_id], current["when"], rating=current["rating"])
        shelves[current["shelf"]].append(card)
    for cards in shelves.values():
        cards.sort(key=itemgetter("when"), reverse=True)
    return shelves
