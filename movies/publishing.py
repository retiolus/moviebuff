"""Publishing what a member did with a film, as whoever did it says it happened.

Every write that a reader elsewhere should hear about calls one of these, saying
what it did; nothing here guesses it from the rows. The note itself is built in
:mod:`fedi`.
"""

from __future__ import annotations

from fedi.models import FediActivity
from fedi.services.entry_notes import (
    announce_off_shelf,
    may_deliver,
    rewrite_unsent,
    take_down,
    widest_standing,
    write_entry_note,
    write_fresh_note,
)
from fedi.services.film_notes import viewing_body, watchlist_body
from fedi.services.movies import ACTION_TO_WIRE, WATCHED, WATCHLIST
from fedi.services.notes import note_at, withdraw_note_at
from fedi.services.tv import WIRE_COMPLETE, WIRE_WISHLIST
from fedi.utils import absolute_url
from moviebuff.viewing_dates import OLDEST_FIRST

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


def publish_viewing(
    watched: Watched, *, sent: bool, news: bool = False, quiet: bool = False
) -> FediActivity | None:
    """Publish a viewing's note, or rewrite it.

    ``sent`` counts only for a first note; ``news`` sends a rewrite whatever the first was;
    ``quiet`` delivers nothing, a rewrite included, as an import does.
    """
    return write_entry_note(
        watched.user,
        watched,
        viewing_body(watched, rewatch=is_a_rewatch(watched)),
        pieces=ACTION_TO_WIRE[WATCHED],
        delivered=not quiet and may_deliver(watched.user),
        sent=sent,
        news=news,
    )


def review_written(review: str, before: tuple | None) -> bool:
    """Whether ``review`` is words written now, over what :func:`said` held ``before``."""
    return bool(review) and (before is None or before[1] != review)


def is_a_rewatch(watched: Watched) -> bool:
    """Whether another viewing of the film still standing comes before this one."""
    first = (
        Watched.objects.filter(user=watched.user, movie_id=watched.movie_id)
        .order_by(*OLDEST_FIRST)
        .first()
    )
    return first is not None and first.pk != watched.pk


def viewing_taken_back(watched: Watched, *, destroyed: bool) -> None:
    """Say a viewing was taken back: its note withdrawn, or the film off the shelf.

    Destroyed, it takes its note with it. Taken back and kept, its note stays where
    it was published. Once no viewing of the film is left on the shelf, the readers
    of the notes still standing about it are told, once, that it has left — those
    of the one that reached furthest; never when no note about it stands.
    """
    user = watched.user
    if destroyed:
        take_down(user, watched)
        if watched.removed_at is not None:
            # Taken back before: it left the shelf then, and was said to then.
            return
    if Watched.objects.filter(user=user, movie_id=watched.movie_id).exists():
        return
    told = Watched.all_viewings.filter(user=user, movie_id=watched.movie_id).values("activity")
    announce_off_shelf(
        user,
        widest_standing(FediActivity.objects.filter(pk__in=told)),
        item_url=absolute_url(f"/movies/details/{watched.movie_id}/"),
        wire_state=WIRE_COMPLETE,
    )


def publish_watchlist_line(entry: Watchlist, *, sent: bool) -> None:
    """Say once that a member means to watch this film, and remember where it was said."""
    user, movie = entry.user, entry.movie
    activity = write_fresh_note(
        user,
        watchlist_body(movie),
        visibility=entry.visibility,
        pieces=ACTION_TO_WIRE[WATCHLIST],
        delivered=may_deliver(user),
        sent=sent,
    )
    if activity is not None:
        Watchlist.objects.filter(pk=entry.pk).update(ap_object_id=activity.object_id)
        entry.ap_object_id = activity.object_id


def watchlist_line_rewritten(entry: Watchlist) -> None:
    """Rewrite a watchlist line's note for the film it names now, delivered to nobody."""
    rewrite_unsent(
        entry.user,
        entry.ap_object_id,
        watchlist_body(entry.movie),
        pieces=ACTION_TO_WIRE[WATCHLIST],
    )


def watchlist_line_taken_back(entry: Watchlist, *, destroyed: bool) -> None:
    """Say a film left the watchlist: its note withdrawn, or the shelf it left.

    Taking a film off the list is a change of shelf and not of sentence, so it
    travels as a ``Remove`` naming the film and the shelf it left, and the note
    stays exactly where it was published. A slip caught inside the correction
    window takes the note down instead. See :mod:`moviebuff.shelf_rows`.
    """
    if not destroyed:
        announce_off_shelf(
            entry.user,
            note_at(entry.user, entry.ap_object_id),
            item_url=absolute_url(f"/movies/details/{entry.movie_id}/"),
            wire_state=WIRE_WISHLIST,
        )
        return
    withdraw_note_at(entry.user, entry.ap_object_id)
