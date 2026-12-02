"""Publishing what a member did with a film, as whoever did it says it happened.

Nothing here guesses what happened from the rows. The note itself is built in :mod:`fedi`.
"""

from __future__ import annotations

from fedi.models import FediActivity
from fedi.services.entry_notes import (
    announce_off_shelf,
    links_names,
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
from fedi.utils import absolute_url, may_deliver
from moviebuff.viewing_dates import OLDEST_FIRST

from .models import Watched, Watchlist


def said(watched: Watched) -> tuple:
    """What a viewing's note says, to tell whether a write changed any of it.

    Includes the audience: a note keeps it for life, another is a new note.
    """
    return (
        watched.rating,
        watched.review,
        watched.spoiler,
        watched.language,
        watched.watched_date,
        watched.watched_precision,
        watched.watched_zone,
        watched.visibility,
    )


def publish_viewing(
    watched: Watched, *, sent: bool, news: bool = False, quiet: bool = False
) -> FediActivity | None:
    """Publish a viewing's note, or rewrite it.

    ``sent`` counts only for a first note; ``news`` sends a rewrite; ``quiet`` delivers nothing.
    """
    delivered = not quiet and may_deliver(watched.user)
    return write_entry_note(
        watched.user,
        watched,
        viewing_body(
            watched,
            rewatch=is_a_rewatch(watched),
            mentions=links_names(watched, delivered=delivered),
        ),
        pieces=ACTION_TO_WIRE[WATCHED],
        delivered=delivered,
        sent=sent,
        news=news,
    )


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

    Once no viewing is left on the shelf, readers of the notes still standing are told once it left.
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
        title=movie,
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

    A change of shelf, not of sentence: a ``Remove`` (:mod:`moviebuff.shelf_rows`).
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
