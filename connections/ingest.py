"""What a member's media server says happened, and what this one does about it.

:func:`receive` stores and queues; :func:`process` understands it later.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from connectors.plugin_payload import (
    EPISODE_ITEM,
    LIKE,
    MARK_PLAYED,
    MARK_UNPLAYED,
    RATE,
    SCROBBLE,
    SEASON_ITEM,
    Watch,
)
from moviebuff.sensitive_titles import NOT_SHOWN, shown_to
from moviebuff.viewings import Held
from notifications.models import Notification
from notifications.services import tell_member
from users.selectors_restrictions import is_held_back

from . import plex
from .entries import ARRIVAL_SPREAD, GRADE, TAKE_BACK, WATCH, subject_of, together
from .gestures import act, log_burst, take_back_plays
from .known_services import PLEX, said_in, service_named, source_of
from .links import what_was_said, written_for
from .models import InboxEvent, MediaServerConnection
from .preparing import prepare
from .unplaced import named_by_link, series_key, titles_waiting

# Caps what whoever posts to the hook can make a row cost.
MAX_BODY_BYTES = 64 * 1024

# The only headers read back: nothing that could carry a credential (a proxy may add authorization).
KEPT_HEADERS = ("Content-Type", "Content-Length", "User-Agent")

# Events kept per connection: enough for "is it working", bounded for a hook left on; oldest drop.
KEPT_EVENTS = 200

# Events waiting on a member's answer are kept apart, so a question outlives a busy week; still
# capped.
KEPT_UNPLACED = 500

# Stalled events one arriving event drags along: small, since a media server waits on the answer.
CATCH_UP = 20

# States an event has already been thought about in: makes a second :func:`process` a no-op.
SETTLED = (InboxEvent.PROCESSED, InboxEvent.IGNORED, InboxEvent.UNRESOLVED)
OPEN = (InboxEvent.RECEIVED, InboxEvent.FAILED)

# The marks a member makes on a whole season at once, read together.
BURSTS = (MARK_PLAYED, MARK_UNPLAYED)


def receive(connection, body: bytes, headers: dict) -> InboxEvent:
    """Write down what arrived, hand it to a worker, and understand nothing.

    Runs while the sender holds a socket open: no TMDB call; a refused event is kept for catch-up.
    """
    # Imported here: the task module reads this one.
    from .tasks import queue_event

    event = InboxEvent.objects.create(
        connection=connection, body=_stored(body), headers=_kept(headers)
    )
    _forget_the_oldest(connection)
    if queue_event(event):
        _catch_up(connection)
    return event


def _catch_up(connection) -> None:
    """Hand the worker whatever the broker refused while it was out, a few at a time.

    Selects rows that wrote a failure sentence: a queued event looks like one nothing took.
    """
    # Imported here for the reason :func:`receive` imports it here.
    from .tasks import queue_event

    waiting = connection.events.filter(status=InboxEvent.RECEIVED).exclude(outcome="")
    for event in waiting.order_by("pk")[:CATCH_UP]:
        if not queue_event(event):
            return
        event.outcome = ""
        event.save(update_fields=["outcome", "updated_at"])


def _forget_the_oldest(connection):
    """Keep this connection's recent history, and let the rest of it go.

    A plugin reporting every progress tick would grow this table for years.
    """
    unplaced = connection.events.filter(status=InboxEvent.UNRESOLVED)
    settled = connection.events.exclude(status=InboxEvent.UNRESOLVED)
    for rows, keep in ((settled, KEPT_EVENTS), (unplaced, KEPT_UNPLACED)):
        kept = rows.order_by("-pk").values_list("pk", flat=True)
        # The oldest row still worth keeping: rows are only added, so order and ids agree.
        last = list(kept[keep - 1 : keep])
        if last:
            rows.filter(pk__lt=last[0]).delete()


def _stored(body) -> str:
    """Return a body as text, capped in bytes, however little sense it makes.

    A cut body fails to parse, which is right; undecodable bytes are replaced so the event shows.
    """
    if isinstance(body, str):
        body = body.encode("utf-8", "replace")
    return bytes(body or b"")[:MAX_BODY_BYTES].decode("utf-8", "replace")


def _kept(headers) -> dict:
    """Keep the few headers worth reading back, whatever case they arrived in."""
    sent = {str(name).lower(): value for name, value in (headers or {}).items()}
    return {name: str(sent[name.lower()])[:255] for name in KEPT_HEADERS if sent.get(name.lower())}


def process(event: InboxEvent) -> InboxEvent:
    """Read one stored event, act on it, and settle the row with what happened.

    Idempotent: settled events are left alone; a replay lands on the row its reference wrote.
    """
    if event.status in SETTLED:
        return event
    if event.connection.service == PLEX:
        plex.complete(event)
    watch = said_in(event)
    if watch is None:
        return _settle(
            event,
            InboxEvent.FAILED,
            "",
            _("This was not a media server webhook: nothing in it said what had happened."),
        )
    reading = _read(event, watch)
    if isinstance(reading, InboxEvent):
        return reading
    if reading.watch.item_kind == EPISODE_ITEM and reading.watch.event in BURSTS:
        return _burst(event, reading)
    if reading.subject is None:
        return _unplaced(event, reading)
    done = act(
        event.connection.user,
        reading.action,
        reading.subject,
        reading.watch,
        event.created_at,
        source=reading.source,
    )
    return _answer(event, reading, done)


@dataclass(frozen=True)
class Reading:
    """What an event turned out to say, and about which title here."""

    watch: Watch
    summary: str
    action: str
    source: str
    subject: object = None
    unplaceable: str = ""


def _read(event, watch):
    """Understand one event, or settle it with the reason it means nothing."""
    summary = _about(watch)
    if is_held_back(event.connection.user_id):
        # The member acting: a frozen or suspended account may not write viewings.
        return _settle(
            event,
            InboxEvent.IGNORED,
            summary,
            _("Your account is held back by the moderators, so this was not written."),
        )
    refused = _pair(event.connection, watch)
    if refused:
        return _settle(event, InboxEvent.IGNORED, summary, refused)
    action, refused = _intent(event.connection, watch)
    if not action:
        return _settle(event, InboxEvent.IGNORED, summary, refused)
    source = source_of(event.connection)
    written = written_for(event.connection.user, watch, source) if action == TAKE_BACK else None
    if written is not None:
        subject, watch = written
        unplaceable = ""
    elif (said := what_was_said(event.connection, watch)).answers:
        watch = named_by_link(watch)
        subject = said.subject
        unplaceable = _(
            "You linked this season, and that numbering has nothing out at that number."
        )
    else:
        subject, unplaceable = subject_of(watch)
    if written is None and subject is not None and not shown_to(event.connection.user, subject):
        subject, unplaceable = None, NOT_SHOWN
    return Reading(watch, summary, action, source, subject, str(unplaceable))


def _unplaced(event, reading) -> InboxEvent:
    prepare(event, reading.watch)
    return _hold(event, reading.summary, reading.unplaceable)


def _answer(event, reading, done, *, suggest=True) -> InboxEvent:
    """Settle an event with what it came to, or leave it waiting with its reason."""
    if done.status != InboxEvent.UNRESOLVED:
        return _settle(event, done.status, reading.summary, done.outcome)
    event.held = done.held
    event.save(update_fields=["held", "updated_at"])
    if suggest and done.held == Held.NOT_OUT:
        prepare(event, reading.watch)
    return _hold(event, reading.summary, done.outcome)


def _burst(event, reading) -> InboxEvent:
    """Read every episode marked or unmarked with this one as one gesture."""
    readings = [(event, reading)]
    for sibling in _siblings(event, reading.watch):
        read = _read(sibling, said_in(sibling))
        if not isinstance(read, InboxEvent):
            readings.append((sibling, read))
    placed = [(one, read) for one, read in readings if read.subject is not None]
    for one, read in readings:
        if read.subject is None:
            _unplaced(one, read)
    user = event.connection.user
    with transaction.atomic():
        MediaServerConnection.objects.select_for_update().get(pk=event.connection_id)
        waiting = set(
            InboxEvent.objects.filter(
                pk__in=[one.pk for one, _read in placed], status__in=OPEN
            ).values_list("pk", flat=True)
        )
        placed = [(one, read) for one, read in placed if one.pk in waiting]
        if reading.watch.event == MARK_UNPLAYED:
            done = take_back_plays(
                user, [(read.watch, read.subject) for _one, read in placed], source=reading.source
            )
            answers = dict.fromkeys(range(len(placed)), done)
        else:
            answers = log_burst(
                user,
                [(read.watch, one.created_at, read.subject) for one, read in placed],
                source=reading.source,
            )
        for index, (one, read) in enumerate(placed):
            _answer(one, read, answers[index], suggest=False)
    for index, (one, read) in enumerate(placed):
        if answers[index].held == Held.NOT_OUT:
            prepare(one, read.watch)
    event.refresh_from_db()
    return event


def _siblings(event, watch):
    """The events still waiting that the same mark sent: same verb and series, at once."""
    found = []
    near = event.connection.events.filter(
        status__in=OPEN,
        created_at__gte=event.created_at - ARRIVAL_SPREAD,
        created_at__lte=event.created_at + ARRIVAL_SPREAD,
    )
    for other in near.exclude(pk=event.pk):
        said = said_in(other)
        if (
            said is not None
            and said.event == watch.event
            and said.item_kind == EPISODE_ITEM
            and series_key(said) == series_key(watch)
            and together(said.played_at, watch.played_at)
        ):
            found.append(other)
    return found


def _settle(event, status, summary, outcome) -> InboxEvent:
    """Leave the row saying what it was about and what came of it, and mark the connection alive.

    Stamped whatever the outcome, only forwards: tells a quiet connection from an unwired one.
    """
    event.status = status
    event.summary = str(summary)[:255]
    event.outcome = str(outcome)[:255]
    event.save(update_fields=["status", "summary", "outcome", "updated_at"])
    connection = event.connection
    if connection.last_event_at is None or connection.last_event_at < event.created_at:
        connection.last_event_at = event.created_at
        connection.save(update_fields=["last_event_at", "updated_at"])
    return event


def _hold(event, summary, unplaceable) -> InboxEvent:
    """Leave an event for the member to place, and tell them if it opens their list.

    Told only when the list was empty before; two simultaneous events can ring twice, harmlessly.
    """
    connection = event.connection
    was_waiting = (
        connection.events.filter(status=InboxEvent.UNRESOLVED).exists()
        and titles_waiting(connection) > 0
    )
    _settle(event, InboxEvent.UNRESOLVED, summary, unplaceable)
    if not was_waiting and titles_waiting(connection):
        _tell_the_queue_opened(event)
    return event


def _tell_the_queue_opened(event) -> None:
    connection = event.connection
    tell_member(
        connection.user,
        kind=Notification.UNPLACED,
        key=f"unplaced:{connection.pk}:{event.pk}",
        url=reverse("unplaced_list"),
        detail=str(service_named(connection.service).name),
    )


def _about(watch) -> str:
    """Name what an event was about, the way the member would name it.

    A series needs its title: "Ozymandias" alone cannot be placed.
    """
    if watch.item_kind == EPISODE_ITEM:
        named = [watch.series_title, _slot(watch.season_number, watch.episode_number), watch.title]
    elif watch.item_kind == SEASON_ITEM:
        named = [watch.series_title or watch.title, _season(watch.season_number)]
    elif watch.year:
        named = [watch.title, f"({watch.year})"]
    else:
        named = [watch.title]
    return " ".join(part for part in named if part) or str(_("Something with no title on it"))


def _slot(season, episode) -> str:
    """Say which episode this is, in the notation every catalogue writes it in."""
    if season is None or episode is None:
        return ""
    return f"S{season:02d}E{episode:02d}"


def _season(number) -> str:
    return "" if number is None else str(_("Season %(number)s") % {"number": number})


def _pair(connection, watch) -> str:
    """Stamp whose account this connection speaks for, or refuse an event that is not theirs.

    The URL proves only the connection and a household shares a server: first event pairs.
    """
    if not watch.remote_user_id:
        return str(_("This event named no account on your media server, so it was left alone."))
    if not connection.remote_user_id:
        _claim(connection, watch)
    if connection.remote_user_id != watch.remote_user_id:
        return str(
            _("This came from %(name)s, which is not the account this connection is paired with.")
            % {"name": watch.remote_user_name or watch.remote_user_id}
        )
    if watch.remote_user_name and connection.remote_user_name != watch.remote_user_name:
        # They renamed themselves on their own server; only the panel reads this.
        connection.remote_user_name = watch.remote_user_name[:120]
        connection.save(update_fields=["remote_user_name", "updated_at"])
    return ""


def _claim(connection, watch) -> None:
    """Write the account onto a connection that has none, and read back what stuck.

    A conditional write: a season played sends concurrent events, and only the first may pair.
    """
    MediaServerConnection.objects.filter(pk=connection.pk, remote_user_id="").update(
        remote_user_id=watch.remote_user_id[:64],
        remote_user_name=watch.remote_user_name[:120],
        updated_at=timezone.now(),
    )
    connection.refresh_from_db(fields=["remote_user_id", "remote_user_name"])


def _intent(connection, watch):
    """Say what this event means on this connection, or why it means nothing.

    Playing and ticking by hand are two switches; an off switch answers with a sentence.
    """
    event = watch.event
    if event == SCROBBLE:
        if not connection.record_plays:
            return "", str(_("Viewings are switched off for this connection."))
        return WATCH, ""
    if event in (MARK_PLAYED, MARK_UNPLAYED):
        if not connection.record_marks:
            return "", str(_("Marks from your server are switched off for this connection."))
        return (WATCH if event == MARK_PLAYED else TAKE_BACK), ""
    if event == RATE:
        if not connection.record_ratings:
            return "", str(_("Ratings are switched off for this connection."))
        if watch.rating is None:
            # A cleared rating must not take a grade off: a media server does not edit what somebody
            # said.
            return "", str(_("No rating came with that, so nothing here was changed."))
        return GRADE, ""
    if event == LIKE:
        return "", str(_("A like or a dislike in Jellyfin is not a grade, so nothing was changed."))
    return "", _passed_over(event)


def _passed_over(event) -> str:
    """Say why an event this server does not act on was passed over.

    A star or a newer verb: the reader hands both over with the verb emptied so the member sees it.
    """
    if event:
        return str(_("Nothing is recorded here for a %(event)s event.") % {"event": event})
    return str(_("MovieBuff does not act on that kind of event."))
