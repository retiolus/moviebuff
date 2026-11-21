"""Publishing a series entry: the one note call, and the standings and wishes it carries.

The lowest of the publishing modules, so that the services writing a standing or a
watchlist line can say what they did without reaching above themselves. A viewing
and a run of episodes are published by :mod:`tv.services.publishing` and
:mod:`tv.services.run_notes`, through :func:`publish_tv_note` here.

Whoever writes a row says what happened to it; nothing here compares the row with
what it held before.
"""

from __future__ import annotations

from django.utils import timezone

from fedi.models import FediActivity
from fedi.services.entry_notes import (
    announce_off_shelf,
    may_deliver,
    take_down,
    write_entry_note,
)
from fedi.services.notes import forget_note
from fedi.services.tv import SHELF_STATE_TO_WIRE
from fedi.services.tv_notes import tv_body
from fedi.utils import absolute_url
from moviebuff.shelf_rows import CORRECTION_WINDOW
from moviebuff.visibility import sayable_in

from ..models import TvProgress, TvWatch, TvWatchlist

# How each shelf standing reads as the opening verb of the sentence a peer with
# no TV support falls back to showing.
STATE_VERBS = {
    "watchlist": "Want to watch",
    "watching": "Watching",
    "watched": "Watched",
    "dropped": "Dropped",
}


def stands_on(user, subject, level, visibility) -> str:
    """Where the season or series holding an episode stands for this member.

    An episode is atomic — the note existing says it was watched — so its own
    standing tells a card nothing. What a card puts a badge beside is the series
    name, at every level, so what the badge needs is how the series is going —
    as far as everyone the note reaches may read it.

    The season first and the series behind it: somebody five episodes into
    season three has a standing on that season, and one who marked the whole
    series without ever touching a season has it a level up. Nothing at all is
    an honest answer, and leaves the note saying only what it says about its
    episode.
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
    # A standing kept from these readers still stands, and saying nothing reads
    # as an episode that finished the series — the one thing it may not say. The
    # episode they may read tells them the series is under way, and no more.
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
    post="",
    review_news=False,
) -> FediActivity | None:
    """Publish the note that carries ``row``, or rewrite it.

    See :func:`fedi.services.entry_notes.write_entry_note` for ``sent``,
    ``delivered`` and ``review_news``.
    """
    subject, level = row.subject, row.level
    if subject is None or level is None:
        return None
    body = tv_body(
        row,
        wire_state=wire_state,
        verb=verb,
        watched_date=watched_date,
        watched=watched,
        watched_precision=watched_precision,
        post=post,
        stands=stands_on(row.user, subject, level, row.visibility),
    )
    return write_entry_note(
        row.user,
        row,
        body,
        pieces=wire_state,
        delivered=delivered,
        sent=sent,
        review_news=review_news,
    )


def item_url(row) -> str:
    """The catalogue address of what a row is about — what a ``Remove`` points at."""
    subject = row.subject
    return absolute_url(subject.get_absolute_url()) if subject is not None else ""


def may_deliver_standing(user, *, is_watchlist=False) -> bool:
    """Whether a change of standing may leave this server.

    The two axes are gated by the two settings a member already has: what they
    mean to watch by ``fedi_watchlist``, what they have watched or given up on by
    ``fedi_watched``.
    """
    return may_deliver(user, "fedi_watchlist" if is_watchlist else "fedi_watched")


# --- Watchlist: the intention -----------------------------------------------


def publish_watchlist_line(entry: TvWatchlist, *, sent: bool) -> None:
    """Say once that a member means to watch this.

    The row carries nothing else anybody else needs told. The one later change
    that is anybody's business is the member taking it off the list, which is a
    change of shelf and not of sentence — see :func:`watchlist_line_taken_back`.
    """
    publish_tv_note(
        entry,
        wire_state=SHELF_STATE_TO_WIRE["watchlist"],
        verb=STATE_VERBS["watchlist"],
        watched_date=None,
        delivered=may_deliver_standing(entry.user, is_watchlist=True),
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


# --- Progress: the fact (watching / watched / dropped) ----------------------


def standing_moved(entry: TvProgress, *, was: str | None, sent: bool) -> None:
    """Publish a standing a member set, now that ``entry`` is written; ``was`` is its state before.

    ``None`` for a row just written. A different standing is a different sentence,
    so it gets a post of its own and the old one stays where it was published.
    Rewriting would have left every reply and boost collected under "Watching"
    hanging off a post that now read "Dropped" — and it is the same row only
    because this table keeps one row per member and subject, which is a storage
    fact, not something anybody said. The old post stays, the history of how the
    series went; except a "Watching" less than an hour old that "Dropped" or
    "Watched" overtakes, which was a false start and is taken down.
    """
    if was is not None and was == entry.state:
        return
    if was is not None:
        if _a_false_start(entry, was):
            take_down(entry.user, entry)
        forget_note(entry)
    # A standing the episodes decided is not a second statement: whoever ticked
    # them has already said it, and this row exists so that shelves need not count
    # episodes to find it out.
    if entry.derived:
        return
    # A watched standing always rides with a viewing, which is the note that
    # carries it — with its date, grade and review — the way a film's durable note
    # is its viewing, not a bare standing.
    if entry.state == TvProgress.WATCHED:
        return
    publish_tv_note(
        entry,
        wire_state=SHELF_STATE_TO_WIRE.get(entry.state, ""),
        verb=STATE_VERBS[entry.state],
        watched_date=None,
        delivered=may_deliver_standing(entry.user),
        sent=sent,
    )


def standing_taken_back(entry: TvProgress, *, destroyed: bool) -> None:
    """Withdraw a standing's note, or say the subject left the shelf it named.

    A counted standing going away is not a retraction — nobody said it, so there
    is nothing to unsay.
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
    """What a viewing's note says, to tell whether a write changed any of it.

    The grade and the words; the day it was seen, and how precisely, which the
    note says in its sentence and its startTime; the spoiler box, which is the
    warning the note is folded under; and who may read it, since a note keeps its
    audience for life.
    """
    return (
        watch.rating,
        watch.review,
        watch.watched_date,
        watch.spoiler,
        watch.visibility,
        watch.watched_precision,
    )


def review_written(review: str, before: tuple | None) -> bool:
    """Whether ``review`` is words written now, over what :func:`said` held ``before``."""
    return bool(review) and (before is None or before[1] != review)


def _a_false_start(entry: TvProgress, was: str) -> bool:
    """Whether the "Watching" ``entry`` said moments ago is overtaken by a standing that ends it."""
    note = entry.activity
    # A count reaching "Watched" is the viewings' business: the one that said more
    # takes the "Watching" down, when it reaches the same readers as news.
    return (
        not entry.derived
        and was == TvProgress.WATCHING
        and entry.state in (TvProgress.DROPPED, TvProgress.WATCHED)
        and note is not None
        and note.deleted_at is None
        and timezone.now() - note.created_at <= CORRECTION_WINDOW
    )
