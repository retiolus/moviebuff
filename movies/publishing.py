"""Publishing what a member did with a film, as whoever did it says it happened.

Every write that a reader elsewhere should hear about calls one of these, saying
what it did; nothing here guesses it from the rows. The note itself is built in
:mod:`fedi`.
"""

from __future__ import annotations

from fedi.models import FediActivity
from fedi.services.entry_notes import (
    may_deliver,
    take_down,
    write_entry_note,
    write_fresh_note,
)
from fedi.services.film_notes import viewing_body, watchlist_body
from fedi.services.movies import ACTION_TO_WIRE, WATCHED, WATCHLIST
from fedi.services.notes import withdraw_note_at
from fedi.services.standings import publish_removal
from fedi.services.tv import WIRE_COMPLETE, WIRE_WISHLIST
from fedi.utils import absolute_url, should_publish_event

from .models import Watched, Watchlist


def said(watched: Watched) -> tuple:
    """What a viewing's note says, to tell whether a write changed any of it.

    The day it was seen, and how precisely; the grade and the words, with the
    warning they are folded under; and who may read it, since a note keeps its
    audience for life and a new one is written for another.
    """
    return (
        watched.rating,
        watched.review,
        watched.spoiler,
        watched.watched_date,
        watched.watched_precision,
        watched.visibility,
    )


def publish_viewing(watched: Watched, *, sent: bool) -> FediActivity | None:
    """Publish a viewing's note, or rewrite the one it has after a change to it.

    ``sent`` is whether the viewing is news, read only if it never published.
    """
    return write_entry_note(
        watched.user,
        watched,
        viewing_body(watched),
        pieces=ACTION_TO_WIRE[WATCHED],
        delivered=may_deliver(watched.user, "fedi_rating_review"),
        sent=sent,
    )


def viewing_taken_back(watched: Watched, *, destroyed: bool) -> None:
    """Say a viewing was taken back: its note withdrawn, or the film off the shelf."""
    if destroyed:
        take_down(watched.user, watched)
        return
    # Taken back, not rewritten: the note stays where it was published and the
    # peers are told the film has left the watched shelf.
    publish_removal(
        watched.user,
        item_url=absolute_url(f"/movies/details/{watched.movie_id}/"),
        wire_state=WIRE_COMPLETE,
        visibility=watched.visibility,
    )


def publish_watchlist_line(entry: Watchlist, *, sent: bool) -> None:
    """Say once that a member means to watch this film, and remember where it was said."""
    user, movie = entry.user, entry.movie
    actor = getattr(user, "fediactor", None)
    if actor is None:
        return
    delivered = may_deliver(user, "fedi_watchlist")
    if delivered and not should_publish_event(actor.id, "WATCHLIST_ADD", movie.id):
        return
    activity = write_fresh_note(
        user,
        watchlist_body(movie),
        visibility=entry.visibility,
        pieces=ACTION_TO_WIRE[WATCHLIST],
        delivered=delivered,
        sent=sent,
    )
    if activity is not None:
        Watchlist.objects.filter(pk=entry.pk).update(ap_object_id=activity.object_id)
        entry.ap_object_id = activity.object_id


def watchlist_line_taken_back(entry: Watchlist, *, destroyed: bool) -> None:
    """Say a film left the watchlist: its note withdrawn, or the shelf it left.

    Taking a film off the list is a change of shelf and not of sentence, so it
    travels as a ``Remove`` naming the film and the shelf it left, and the note
    stays exactly where it was published. A slip caught inside the correction
    window takes the note down instead. See :mod:`moviebuff.shelf_rows`.
    """
    if not destroyed:
        publish_removal(
            entry.user,
            item_url=absolute_url(f"/movies/details/{entry.movie_id}/"),
            wire_state=WIRE_WISHLIST,
            visibility=entry.visibility,
        )
        return
    withdraw_note_at(entry.user, entry.ap_object_id)
