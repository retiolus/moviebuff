"""Publishing a series entry: the one note call, and the standings and wishes it carries."""

from __future__ import annotations

from django.utils import timezone

from fedi.models import FediActivity
from fedi.services.entry_notes import (
    announce_off_shelf,
    links_names,
    take_down,
    write_entry_note,
)
from fedi.services.notes import forget_note
from fedi.services.tv import SHELF_STATE_TO_WIRE
from fedi.services.tv_notes import tv_body
from fedi.utils import absolute_url, may_deliver
from moviebuff.shelf_rows import CORRECTION_WINDOW
from moviebuff.time_zones import counting_days_for
from moviebuff.visibility import sayable_in

from ..models import TvProgress, TvWatch, TvWatchlist

# How each shelf standing reads as the opening verb of a peer's fallback sentence.
STATE_VERBS = {
    "watchlist": "Want to watch",
    "watching": "Watching",
    "watched": "Watched",
    "dropped": "Dropped",
}


def stands_on(user, subject, level, visibility) -> str:
    """Where the season or series holding an episode stands for this member.

    Season first, then series; nothing at all is an honest answer.
    """
    if level != "episode":
        return ""
    season = subject.season
    kept_back = False
    for container, field in ((season, "season"), (season.show, "show")):
        held = (
            TvProgress.objects.live()
            .filter(user=user, **{field: container})
            .values_list("state", "visibility")
            .first()
        )
        if held is None:
            continue
        state, kept_for = held
        if kept_for in sayable_in(visibility):
            return SHELF_STATE_TO_WIRE.get(state, "")
        kept_back = True
    # A standing kept from these readers still stands: saying nothing would read as the episode
    # finishing the series. They are told it is under way, no more.
    return SHELF_STATE_TO_WIRE[TvProgress.WATCHING] if kept_back else ""


def publish_tv_note(
    row,
    *,
    wire_state,
    verb,
    watched_date,
    delivered,
    sent=None,
    watched=(),
    watched_precision=None,
    watched_zone="",
    post="",
    news=False,
) -> FediActivity | None:
    """Publish the note that carries ``row``, or rewrite it.

    See :func:`fedi.services.entry_notes.write_entry_note` for ``sent``, ``delivered`` and ``news``.
    """
    subject, level = row.subject, row.level
    if subject is None or level is None:
        return None
    # An evening's day is its author's, whoever rewrites its note; a viewing's is its own.
    with counting_days_for(row.user):
        body = tv_body(
            row,
            wire_state=wire_state,
            verb=verb,
            watched_date=watched_date,
            watched=watched,
            watched_precision=watched_precision,
            watched_zone=watched_zone,
            post=post,
            stands=stands_on(row.user, subject, level, row.visibility),
            mentions=links_names(row, delivered=delivered),
        )
    return write_entry_note(
        row.user,
        row,
        body,
        pieces=wire_state,
        delivered=delivered,
        sent=sent,
        news=news,
    )


def item_url(row) -> str:
    """The catalogue address of what a row is about, which a ``Remove`` points at."""
    subject = row.subject
    return absolute_url(subject.get_absolute_url()) if subject is not None else ""


def publish_watchlist_line(entry: TvWatchlist, *, sent: bool) -> None:
    """Say once that a member means to watch this.

    Only taking it off the list is later news: a change of shelf, not of sentence.
    """
    publish_tv_note(
        entry,
        wire_state=SHELF_STATE_TO_WIRE["watchlist"],
        verb=STATE_VERBS["watchlist"],
        watched_date=None,
        delivered=may_deliver(entry.user),
        sent=sent,
    )


def watchlist_line_taken_back(entry: TvWatchlist, *, destroyed: bool) -> None:
    """Withdraw the note of a line that was a slip, or say the subject left the list."""
    if destroyed:
        take_down(entry.user, entry)
        return
    announce_off_shelf(
        entry.user,
        entry.activity,
        item_url=item_url(entry),
        wire_state=SHELF_STATE_TO_WIRE["watchlist"],
    )


def standing_moved(entry: TvProgress, *, was: str | None, sent: bool) -> None:
    """Publish a standing a member set, now that ``entry`` is written; ``was`` is its state before.

    A different standing is a post of its own: replies under "Watching" must not sit on "Dropped".
    """
    if was is not None and was == entry.state:
        return
    if was is not None:
        if _a_false_start(entry, was):
            take_down(entry.user, entry)
        forget_note(entry)
    # A standing the episodes decided is not a second statement: whoever ticked them already said
    # it.
    if entry.derived:
        return
    # A watched standing rides with a viewing, which carries it with date, grade and review.
    if entry.state == TvProgress.WATCHED:
        return
    publish_tv_note(
        entry,
        wire_state=SHELF_STATE_TO_WIRE.get(entry.state, ""),
        verb=STATE_VERBS[entry.state],
        watched_date=None,
        delivered=may_deliver(entry.user),
        sent=sent,
    )


def standing_taken_back(entry: TvProgress, *, destroyed: bool) -> None:
    """Withdraw a standing's note, or say the subject left the shelf it named.

    A counted standing going away is not a retraction: nobody said it.
    """
    if entry.derived:
        return
    if destroyed:
        take_down(entry.user, entry)
        return
    announce_off_shelf(
        entry.user,
        entry.activity,
        item_url=item_url(entry),
        wire_state=SHELF_STATE_TO_WIRE.get(entry.state, ""),
    )


def said(watch: TvWatch) -> tuple:
    """What a viewing's note says, to tell whether a write changed any of it, audience included."""
    return (
        watch.rating,
        watch.review,
        watch.watched_date,
        watch.spoiler,
        watch.visibility,
        watch.watched_precision,
        watch.watched_zone,
        watch.language,
    )


def _a_false_start(entry: TvProgress, was: str) -> bool:
    """Whether the "Watching" ``entry`` said moments ago is overtaken by a standing that ends it."""
    note = entry.activity
    # A count reaching "Watched" is the viewings' business: that note takes the "Watching" down.
    return (
        not entry.derived
        and was == TvProgress.WATCHING
        and entry.state in (TvProgress.DROPPED, TvProgress.WATCHED)
        and note is not None
        and note.deleted_at is None
        and timezone.now() - note.created_at <= CORRECTION_WINDOW
    )
