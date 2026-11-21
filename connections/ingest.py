"""What a member's media server says happened, and what this one does about it.

Nothing here was asked for. A machine in somebody's living room posts an event
whenever it decides something happened, and this server's whole part in that
exchange is to believe it quickly and understand it later. That is the opposite
of :mod:`connections.services` next door, where every call goes out because a
member pressed a button, and it is why the half that answers and the half that
asks are modules of their own: they have different deadlines, different dangers
and, as it turns out, not one function in common.

Two halves with a queue between them, and the split is the whole design. A
webhook is a promise to answer in milliseconds: a media server sitting at the end
of a domestic uplink retries what it thinks failed and gives up on what hung, so
:func:`receive` writes the body down, hands it to a worker and stops. Everything
that could be slow or wrong — and understanding somebody else's JSON is all of
it — happens in :func:`process` afterwards. That is the shape
:class:`fedi.models.FediInboxActivity` already has, for exactly the same reason.

:func:`process` is where the judgement lives. It reads the payload, settles
whether the account on the far side is the one this connection was paired with,
and works out what the event means for a member who has switched half of it off.
What is left it hands to :mod:`connections.entries`, which finds the title in this
catalogue and writes the entry — and the row is left with a sentence about what
arrived and a sentence about what became of it, whichever way it went. Those two
sentences are the whole of what the settings panel has to show, and the case that
most needs explaining is the one where nothing was written. So an event this
server passes over is recorded as carefully as one it acts on: a member who
ticked too many boxes in their plugin should be able to read why nothing
happened.

None of this is a backfill, and the difference is not merely which file it sits
in. What arrives here is tonight, so it is announced like anything else a member
logs. :func:`connections.services.pull` goes and fetches a decade nobody wants
told about, and earns that silence honestly by travelling as a record down the
import road — see :mod:`fedi.services.entry_notes` — rather than around it. An event this
server never asked for is news; a past it went out and asked for is not.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from connectors.plugin_payload import (
    EPISODE_ITEM,
    MARK_PLAYED,
    MARK_UNPLAYED,
    RATE,
    SCROBBLE,
    SEASON_ITEM,
    Watch,
)
from connectors.plugin_payload import read as read_payload
from moviebuff.viewings import Held
from notifications.models import Notification
from notifications.services import tell_member
from users.selectors_restrictions import is_held_back

from .entries import ARRIVAL_SPREAD, GRADE, TAKE_BACK, WATCH, subject_of, together
from .gestures import act, log_burst, take_back_plays
from .known_services import service_named, source_of
from .links import what_was_said, written_for
from .models import InboxEvent, MediaServerConnection
from .preparing import prepare
from .unplaced import named_by_link, series_key, titles_waiting

# Far more than any of these payloads runs to, and far less than anything that
# would hurt. The cap exists so that whoever is posting to the hook does not get
# to decide what a row of this table costs.
MAX_BODY_BYTES = 64 * 1024

# The only headers worth reading back: enough to tell a misconfigured sender or a
# truncated body from a real event, and nothing that could be carrying a
# credential. A member's own reverse proxy is free to add an authorization header
# of its own, and this table is read from the admin.
KEPT_HEADERS = ("Content-Type", "Content-Length", "User-Agent")

# How much of one connection's history is kept. Enough that a member coming back
# in the evening can see what their server has been doing all day, and few enough
# that a hook left switched on by mistake cannot grow this table without end.
# What is dropped is the oldest, because the question the panel answers — is this
# thing working — is only ever asked of the last few rows.
KEPT_EVENTS = 200

# How many events waiting on a member's answer are kept, on top of those. Apart,
# because a question must not disappear because a server was busy that week, and
# capped all the same, because a library named so that nothing matches can send
# thousands of them.
KEPT_UNPLACED = 500

# How many stalled events one arriving event drags along behind it. Small on
# purpose: this happens with a media server waiting on the answer, and a backlog
# is drained over the next few events rather than in front of this one.
CATCH_UP = 20

# The states an event has already been thought about in. Read once at the top of
# :func:`process`, which is what makes running it twice a no-op the second time.
SETTLED = (InboxEvent.PROCESSED, InboxEvent.IGNORED, InboxEvent.UNRESOLVED)
OPEN = (InboxEvent.RECEIVED, InboxEvent.FAILED)

# The marks a member makes on a whole season at once, read together.
BURSTS = (MARK_PLAYED, MARK_UNPLAYED)


# --- Taking an event in -----------------------------------------------------


def receive(connection, body: bytes, headers: dict) -> InboxEvent:
    """Write down what arrived, hand it to a worker, and understand nothing.

    Deliberately stupid, and every line of it is the deadline: whatever this does
    happens while a media server holds a socket open waiting for a number. So the
    body is stored as it came, unread — not parsed, not matched against the
    catalogue, and above all not written to anybody's account, because deciding
    what it means can mean a call to TMDB and a request may never make one.

    An event that could not be queued is still kept. The broker being out is this
    server's problem rather than the member's, and a body dropped because nothing
    was listening is a viewing nobody can ever get back. Keeping it is only half
    a promise, though, so the first event that does get through afterwards takes
    the stalled ones with it — that being the moment this server knows for
    certain there is something on the other end again.
    """
    # Imported here rather than at the top: the task module reads this one, and
    # the two would otherwise import each other on the way up.
    from .tasks import queue_event

    event = InboxEvent.objects.create(
        connection=connection, body=_stored(body), headers=_kept(headers)
    )
    _forget_the_oldest(connection)
    if queue_event(event):
        _catch_up(connection)
    return event


def _catch_up(connection) -> None:
    """Hand the worker whatever the broker refused while it was out.

    A few at a time, because this runs while a media server holds a socket open
    and a backlog of two hundred is not something to work through in front of
    one. Events keep arriving, so the queue drains over the next few of them.

    Only the rows that said out loud they could not be handed over. An event
    still waiting its turn on a working queue looks exactly like one nothing ever
    took, and there is no reading of this table that tells them apart — so what
    is read instead is the sentence the failure wrote, which is cleared the
    moment the event is taken, and never written by anything else.
    """
    # Imported here for the reason :func:`receive` above imports it here.
    from .tasks import queue_event

    waiting = connection.events.filter(status=InboxEvent.RECEIVED).exclude(outcome="")
    for event in waiting.order_by("pk")[:CATCH_UP]:
        if not queue_event(event):
            return
        event.outcome = ""
        event.save(update_fields=["outcome", "updated_at"])


def _forget_the_oldest(connection):
    """Keep this connection's recent history, and let the rest of it go.

    Every event is a body somebody else's machine chose the size of, and nothing
    up to here has any reason to stop arriving: a plugin left reporting every
    progress tick sends one every few seconds, for as long as anything is
    playing, for years. The viewings it wrote are the member's and are kept
    elsewhere; these rows are only the record of what arrived, and a record that
    grows for ever is one nobody reads the useful end of anyway.
    """
    unplaced = connection.events.filter(status=InboxEvent.UNRESOLVED)
    settled = connection.events.exclude(status=InboxEvent.UNRESOLVED)
    for rows, keep in ((settled, KEPT_EVENTS), (unplaced, KEPT_UNPLACED)):
        kept = rows.order_by("-pk").values_list("pk", flat=True)
        # The oldest row still worth keeping. Everything below it is behind the
        # window, and rows are only ever added, so their order and their ids agree.
        last = list(kept[keep - 1 : keep])
        if last:
            rows.filter(pk__lt=last[0]).delete()


def _stored(body) -> str:
    """Return a body as text, capped, however little sense it makes.

    Capped in bytes rather than characters, since bytes are what the sender spent
    and what the column costs. A body cut short here will not parse, and that is
    the right answer rather than a shame: what it said past the cap is not
    something this server read. Undecodable bytes are replaced for the same
    reason — an event recorded as unreadable is one a member can be shown, and a
    refusal in the view would leave them nothing at all.
    """
    if isinstance(body, str):
        body = body.encode("utf-8", "replace")
    return bytes(body or b"")[:MAX_BODY_BYTES].decode("utf-8", "replace")


def _kept(headers) -> dict:
    """Keep the few headers worth reading back, whatever case they arrived in."""
    sent = {str(name).lower(): value for name, value in (headers or {}).items()}
    return {name: str(sent[name.lower()])[:255] for name in KEPT_HEADERS if sent.get(name.lower())}


# --- Working out what it meant -----------------------------------------------


def process(event: InboxEvent) -> InboxEvent:
    """Read one stored event, act on it, and settle the row with what happened.

    Idempotent, and it has to be from several directions at once: a media server
    retries a hook it believes failed, a worker can be handed the same id twice,
    and a member can ask for a row to be read again. An event already settled is
    left exactly as it was. One that was merely received, or that failed, is read
    again — a failure here is as often a database that went away as a body that
    will never parse, and re-reading a body that will never parse simply fails the
    same way it did before.

    That guard is a courtesy rather than the whole of it. Every viewing written below
    carries the reference the far side names it by, and it is that reference,
    enforced by a constraint, which makes a replayed event land on the row it
    already wrote instead of doubling somebody's evening.
    """
    if event.status in SETTLED:
        return event
    watch = read_payload(event.body)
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
        # The hook has answered and stored the event; what a viewing writes is the
        # member acting, which a frozen or suspended account may not do.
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
        read = _read(sibling, read_payload(sibling.body))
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
        said = read_payload(other.body)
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

    The connection is stamped whatever the outcome, because the question its panel
    answers is not "what was written" but "is this thing working at all" — an
    event refused, passed over or unreadable is still a member's server reaching
    this one, and a connection gone quiet must not look like one that was never
    wired up. Stamped from when the event arrived rather than from now, and only
    forwards, so reading an old row again does not rewrite the present.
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

    Told only when the list was empty before: a binge of twelve unknown episodes is
    one thing to do, not twelve rings, and what arrives while the list stands open
    is on the page the first notification leads to. Two events read at the same
    moment can both find it empty, which rings twice and does no other harm.

    The bodies held are read only when some are held, and the list counted after
    only when it was empty: what is held may be nothing the member is asked about,
    a rating alone or a viewing since taken back.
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

    A title on its own is not enough for a series: "Ozymandias" is an episode of
    something, and a row in the panel saying only that is one nobody can place.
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

    An authorization check, not a nicety. One media server serves a household, the
    admin of one is free to forget the plugin's own per-user filter, and the hook
    URL proves nothing beyond which connection it names — so the account named by
    the first event is the account this connection will write for, and every event
    naming another is refused rather than written. Being unpaired is the only
    moment that is decided, which is why clearing the pairing is something only a
    member ever does, deliberately.

    An event naming nobody is refused too. It cannot be checked against anything,
    and an unchecked write to somebody's diary is the failure this guard exists
    for.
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
        # They renamed themselves on their own server. Only the panel reads this,
        # and a panel naming an account they no longer have is a panel they cannot
        # check against.
        connection.remote_user_name = watch.remote_user_name[:120]
        connection.save(update_fields=["remote_user_name", "updated_at"])
    return ""


def _claim(connection, watch) -> None:
    """Write the account onto a connection that has none, and read back what stuck.

    Said as a condition on the row rather than as a read and then a save. A member
    marking a whole season played sends one event per episode inside the same
    second, several workers take them at once, and two of them reading an unpaired
    connection would each write their own answer to the one question this
    connection only ever answers once. The condition is what makes the first
    write the one that counts; reading the row back afterwards is what leaves the
    loser judging its event against what was written rather than against the
    blank it happened to read.
    """
    MediaServerConnection.objects.filter(pk=connection.pk, remote_user_id="").update(
        remote_user_id=watch.remote_user_id[:64],
        remote_user_name=watch.remote_user_name[:120],
        updated_at=timezone.now(),
    )
    connection.refresh_from_db(fields=["remote_user_id", "remote_user_name"])


def _intent(connection, watch):
    """Say what this event means on this connection, or why it means nothing.

    Playing something through and ticking it by hand are two verbs and read
    against two different switches, which is the whole reason the plugin keeps
    them apart on the wire. Somebody who asked for their marks and not their
    playback would otherwise get both, and would have no way to say so.

    Each verb is read against the switch the member set for it, and a switch
    turned off answers with a sentence rather than silence. They chose it, but
    they chose it weeks ago in another window, and "nothing happened" is not
    something anybody can act on.
    """
    event = watch.event
    if event == SCROBBLE:
        if not connection.record_plays:
            return "", str(_("Viewings from this server are switched off for this connection."))
        return WATCH, ""
    if event in (MARK_PLAYED, MARK_UNPLAYED):
        if not connection.record_marks:
            return "", str(_("Marks made on this server are switched off for this connection."))
        return (WATCH if event == MARK_PLAYED else TAKE_BACK), ""
    if event == RATE:
        if not connection.record_ratings:
            return "", str(_("Ratings from this server are switched off for this connection."))
        if watch.rating is None:
            # The rating was cleared rather than given. Taking a grade off here on
            # the strength of that would be a media server editing what somebody
            # said about a film, which is not what any of these switches offered.
            return "", str(_("No rating came with that, so nothing here was changed."))
        return GRADE, ""
    return "", _passed_over(event)


def _passed_over(event) -> str:
    """Say why an event this server does not act on was passed over.

    Not a failure, and worth a row rather than a silence. Two things land here.
    A member starring something sends an edit this catalogue has no shelf for
    yet, and a plugin newer than this server sends a verb that had not been
    invented when this was written — the reader hands both over with the verb
    emptied rather than refusing the document, precisely so that a member can
    read what arrived instead of watching nothing happen.
    """
    if event:
        return str(_("Nothing is recorded here for a %(event)s event.") % {"event": event})
    return str(_("This server does not act on that kind of event."))
