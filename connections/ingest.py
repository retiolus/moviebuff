"""What a member's media server says happened, and what this one does about it.

Nothing here was asked for. A machine in somebody's living room posts an event
whenever it decides something happened, and this server's whole part in that
exchange is to believe it quickly and understand it later. That is the opposite
of :mod:`connections.services` next door, where every call goes out because a
member pressed a button, and it is why one connection is two modules: the half
that answers and the half that asks have different deadlines, different dangers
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
works out what the event means for a member who has switched half of it off,
finds the title in this catalogue, and writes the mark — leaving the row with a
sentence about what arrived and a sentence about what became of it, whichever way
it went. Those two sentences are the whole of what the settings panel has to
show, and the case that most needs explaining is the one where nothing was
written. So an event this server passes over is recorded as carefully as one it
acts on: a member who ticked too many boxes in their plugin should be able to
read why nothing happened.

None of this is a backfill, and the difference is not merely which file it sits
in. What arrives here is tonight, so it is announced like anything else a member
logs. :func:`connections.services.pull` goes and fetches a decade nobody wants
told about, and earns that silence honestly by travelling as a record down the
import road — see :mod:`fedi.backfill` — rather than around it. An event this
server never asked for is news; a past it went out and asked for is not.
"""

from __future__ import annotations

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from connectors.jellyfin_payload import (
    EPISODE_ITEM,
    MARK_PLAYED,
    MARK_UNPLAYED,
    RATE,
    SCROBBLE,
    SEASON_ITEM,
    SERIES_ITEM,
    STOP,
)
from connectors.jellyfin_payload import read as read_third_party
from connectors.plugin_payload import read as read_our_plugin
from moviebuff.shelf_rows import retract
from moviebuff.viewings import SOURCE_JELLYFIN
from movies.models import PROVIDER_IMDB as FILM_IMDB
from movies.models import PROVIDER_TMDB as FILM_TMDB
from movies.models import Movie, Watched
from movies.selectors import logged_entry, resolve_movie
from movies.services import catalogue_movie, unlog_movie
from tv.models import PROVIDER_IMDB as SHOW_IMDB
from tv.models import PROVIDER_TMDB as SHOW_TMDB
from tv.models import PROVIDER_TVDB as SHOW_TVDB
from tv.models import TvEpisode, TvShow, TvWatch, subject_field
from tv.selectors import logged_watch, resolve_subject
from tv.services import (
    clear_progress,
    clear_ticks_from,
    ensure_episode,
    ensure_show,
    quick_watch,
    recompute_progress,
    set_watched,
)

from .models import InboxEvent, MediaServerConnection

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

# How many stalled events one arriving event drags along behind it. Small on
# purpose: this happens with a media server waiting on the answer, and a backlog
# is drained over the next few events rather than in front of this one.
CATCH_UP = 20

# The states an event has already been thought about in. Read once at the top of
# :func:`process`, which is what makes running it twice a no-op the second time.
SETTLED = (InboxEvent.PROCESSED, InboxEvent.IGNORED, InboxEvent.UNRESOLVED)

# What an event turned out to mean here, which is a shorter list than the verbs a
# media server has: it was watched, it was taken back, or it was graded.
WATCH = "watch"
TAKE_BACK = "take back"
GRADE = "grade"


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
    kept = connection.events.order_by("-pk").values_list("pk", flat=True)
    # The oldest row still worth keeping. Everything below it is behind the
    # window, and rows are only ever added, so their order and their ids agree.
    last = list(kept[KEPT_EVENTS - 1 : KEPT_EVENTS])
    if last:
        connection.events.filter(pk__lt=last[0]).delete()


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

    That guard is a courtesy rather than the whole of it. Every mark written below
    carries the reference the far side names it by, and it is that reference,
    enforced by a constraint, which makes a replayed event land on the row it
    already wrote instead of doubling somebody's evening.
    """
    if event.status in SETTLED:
        return event
    watch = _read(event.body)
    if watch is None:
        return _settle(
            event,
            InboxEvent.FAILED,
            "",
            _("This was not a media server webhook: nothing in it said what had happened."),
        )
    summary = _about(watch)
    refused = _pair(event.connection, watch)
    if refused:
        return _settle(event, InboxEvent.IGNORED, summary, refused)
    action, refused = _intent(event.connection, watch)
    if not action:
        return _settle(event, InboxEvent.IGNORED, summary, refused)
    subject, unplaceable = _subject_of(watch)
    if subject is None:
        return _settle(event, InboxEvent.UNRESOLVED, summary, unplaceable)
    status, outcome = _act(event.connection.user, action, subject, watch, event.created_at)
    return _settle(event, status, summary, outcome)


def _read(body):
    """Return what a body says, whichever of the two plugins wrote it.

    Ours is tried first, and the order is the answer rather than an optimisation:
    its documents say which version they are, so a body that is not one is
    refused outright instead of being half-read. The third-party reader has no
    such marker and is willing — a payload it has never seen still comes back as
    an event with no verb — so putting it first would mean it swallowed ours and
    called every one of them unknown.

    Both are tried because a member's server is a machine this one does not
    administer. Somebody running the third-party plugin today does not stop being
    connected the day ours is published, and nothing here should make them
    re-do a setup that works.
    """
    return read_our_plugin(body) or read_third_party(body)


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

    A scrobble is the one verb that always means watched: it fires once, when
    playback passes nine tenths of the runtime, which is as close to "they saw it"
    as a media server ever gets. A stop is not — it fires whenever playback ends,
    and the only thing in it that can say the film was finished is the user data
    travelling beside it, so somebody who gave up twenty minutes in has not
    watched anything.

    Each verb is read against the switch the member set for it, and a switch
    turned off answers with a sentence rather than silence. They chose it, but
    they chose it weeks ago in another window, and "nothing happened" is not
    something anybody can act on.
    """
    event = watch.event
    if event in (SCROBBLE, STOP):
        if not connection.record_plays:
            return "", str(_("Viewings from this server are switched off for this connection."))
        if event == SCROBBLE or watch.played:
            return WATCH, ""
        return "", str(_("Playback stopped without the item having been played through."))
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

    Not a failure, and the difference matters to somebody who has just ticked
    every box their plugin offers. A play, a pause and a progress tick say how far
    through something they are, which this catalogue does not record at all. An
    event with no name here is the same answer for another reason — the plugin
    nobody maintains has gained a verb between two of its releases — and both are
    worth a row that says so rather than a silence.
    """
    if event:
        return str(_("Nothing is recorded here for a %(event)s event.") % {"event": event})
    return str(_("This server does not act on that kind of event."))


# --- Finding the title in this catalogue -------------------------------------


def _subject_of(watch):
    """Return what this catalogue calls the thing that was watched, and why it could not.

    Reaching TMDB for a title nobody here holds is legitimate: this runs on a
    worker, never inside a request. What it must not do is guess. A title matched
    by its name would file somebody's evening under a film they have never seen,
    and a row saying plainly that nothing here answers to it is worth more to them
    than a wrong one nobody notices.
    """
    if watch.is_movie:
        return _film(watch.ids), str(_("Nothing in this catalogue answers to that film."))
    if watch.item_kind == EPISODE_ITEM:
        return _episode(watch), str(_("Nothing in this catalogue answers to that episode."))
    if watch.item_kind == SERIES_ITEM:
        return _series(watch.ids), str(_("Nothing in this catalogue answers to that series."))
    if watch.item_kind == SEASON_ITEM:
        # A season travels with its own numbers and without its series', since the
        # payload only carries a series beside an episode. Its numbers are in a
        # catalogue's season space rather than its show space, so reading one as
        # the other would file this under whichever unrelated series happened to
        # share the figure. Nothing is lost by refusing: marking a season on a
        # media server marks its episodes too, and those arrive as events of their
        # own, each of which says which series it belongs to.
        return None, str(_("A season on its own does not say which series it belongs to."))
    return None, str(_("This server has no shelf for that kind of item."))


def _film(ids):
    """Return the film these numbers name, cataloguing it from TMDB if it is new."""
    tmdb_id = _number(ids.get("tmdb"))
    movie = resolve_movie(FILM_TMDB, tmdb_id) or resolve_movie(FILM_IMDB, ids.get("imdb"))
    if movie is not None:
        return movie
    # Fetched rather than refused: a member's own library is full of films nobody
    # on this server has opened a page for yet. Only the TMDB number can do it —
    # an IMDb id finds what is already here and catalogues nothing.
    return catalogue_movie(tmdb_id) if tmdb_id else None


def _series(ids):
    """Return the show these numbers name, ingesting it from TMDB if it is new."""
    tmdb_id = _number(ids.get("tmdb"))
    for provider, value in (
        (SHOW_TMDB, tmdb_id),
        (SHOW_TVDB, ids.get("tvdb")),
        (SHOW_IMDB, ids.get("imdb")),
    ):
        subject = resolve_subject(provider, value)
        # Taken only when it is a show. The secondary table holds seasons and
        # episodes under providers of their own, and a number landing on one of
        # those is not the series this event was about.
        if isinstance(subject, TvShow):
            return subject
    return ensure_show(tmdb_id) if tmdb_id else None


def _episode(watch):
    """Return the canonical episode an event names, opening its season if need be.

    Reached through the series and the two numbers rather than through the
    episode's own ids, and that is not a shortcut passed over. A media server
    numbers an episode in whichever catalogue happened to scan it, in an id space
    of its own; the same figure read as a series id would land on an unrelated
    show. The series is the one identity both sides agree on, and the numbers
    beside it are what this catalogue already resolves an episode by.
    """
    show = _series(watch.series_ids)
    if show is None or watch.season_number is None or watch.episode_number is None:
        return None
    return ensure_episode(show, watch.season_number, watch.episode_number)


def _number(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


# --- Writing it down ---------------------------------------------------------


def _act(user, action, subject, watch, stamped):
    """Do what the event said, and return the status and the sentence for the row."""
    if action == TAKE_BACK:
        return _take_back(user, subject, watch)
    if action == GRADE:
        return _grade(user, subject, watch)
    return _log(user, subject, watch, stamped)


def _reference(watch, stamped) -> str:
    """Name this viewing the way the far side names it: one item, on one day.

    The trade-off is the whole of the choice. The item's id alone would say "this
    film, ever", so a member watching something again next month would find the
    second viewing silently refused for good. The full timestamp would say "this
    file, at this instant", so a hook replayed — and every media server replays
    one it thinks failed — would double the evening. A day is where the two stop
    hurting: the same event arriving three times before midnight is one viewing,
    and a genuine rewatch in October gets a row of its own.

    Which day, when the event carries no moment of its own, is the day it
    arrived — never the day a worker got round to it. A mark made on something
    never played carries no time at all, and dating one by the clock at the
    moment it is read would let a queue that drained across midnight write two
    viewings for one evening, and write different ones each time it was read.
    """
    day = timezone.localdate(watch.played_at or stamped)
    return f"{watch.item_id}:{day.isoformat()}"[:255]


def _log(user, subject, watch, stamped):
    if isinstance(subject, Movie):
        return _log_film(user, subject, watch, stamped)
    return _log_subject(user, subject, watch, stamped)


def _log_film(user, movie, watch, stamped):
    """Write the viewing, and let the constraint answer for an event seen before."""
    reference = _reference(watch, stamped)
    try:
        with transaction.atomic():
            Watched.objects.create(
                user=user,
                movie=movie,
                watched_date=watch.played_at or stamped,
                rating=watch.rating,
                source=SOURCE_JELLYFIN,
                source_ref=reference,
            )
    except IntegrityError:
        # The database has answered: something of ours already carries this name.
        # Asked of the rows instead, the question would have the wrong answer — a
        # viewing taken back is kept rather than destroyed and is hidden from the
        # default reader, so a replay would quietly write it a second time and
        # undo the member's retraction on their behalf.
        return InboxEvent.IGNORED, _refused(
            Watched.all_viewings.filter(user=user, source=SOURCE_JELLYFIN, source_ref=reference)
        )
    return InboxEvent.PROCESSED, _("Logged as watched.")


def _log_subject(user, subject, watch, stamped):
    """Log a series subject through the same door a member's own tap goes through."""
    if logged_watch(subject, user) is not None:
        return InboxEvent.IGNORED, _("This was already logged on your account.")
    reference = _reference(watch, stamped)
    try:
        with transaction.atomic():
            # Through quick_watch rather than around it. It is what opens and
            # settles the run a tick belongs to, and the run is the reason twelve
            # episodes watched back to back publish one note instead of twelve —
            # which is the difference between a member's followers seeing an
            # evening and seeing a flood.
            quick_watch(user, subject, source=SOURCE_JELLYFIN, source_ref=reference)
    except IntegrityError:
        return InboxEvent.IGNORED, _refused(
            TvWatch.all_viewings.filter(user=user, source=SOURCE_JELLYFIN, source_ref=reference)
        )
    return InboxEvent.PROCESSED, _("Logged as watched.")


def _refused(rows) -> str:
    """Say which of the two things a refused write meant, since they read alike.

    The constraint fires on a viewing that is already standing and on one the
    member has since taken back, and telling somebody the second was already
    recorded is the one sentence here that is false: their shelf does not hold
    it, and reading the row again will not put it there. So the two are told
    apart and each is said.

    What is not done is putting it back. Nothing in a payload distinguishes a
    delivery a media server repeated from a mark somebody made a second time on
    purpose, and between undoing a member's retraction on a guess and leaving
    them to mark it here themselves, only one of those is recoverable.
    """
    if rows.filter(removed_at__isnull=False).exists():
        return str(_("You took that viewing back here, so it was left where you put it."))
    return str(_("This viewing was already recorded from your media server."))


def _take_back(user, subject, watch):
    """Undo what this connection wrote, and nothing else.

    An unmark on a media server is about a file on somebody's disk. It is not them
    taking back an evening they logged here by hand, and it never reaches one: the
    only rows it can touch are those carrying this connection's own reference to
    that item, whatever day it was written on.

    What goes is the mark, the note the peers were told about, and the ticks that
    mark swept in below it — those last found by the name this connection wrote
    them under, since a viewing somebody sat and ticked off here carries another.
    The standing goes with them when nothing of the member's own is left holding
    it up; where they have viewings of their own beside ours, the standing is
    theirs and only the count underneath is taken again.
    """
    prefix = f"{watch.item_id}:"
    if isinstance(subject, Movie):
        return _take_back_film(user, subject, prefix)
    return _take_back_subject(user, subject, prefix)


def _take_back_film(user, movie, prefix):
    ours = Watched.objects.filter(
        user=user, movie=movie, source=SOURCE_JELLYFIN, source_ref__startswith=prefix
    )
    if not ours.exists():
        return InboxEvent.IGNORED, _("Nothing this connection logged for that film is on record.")
    if Watched.objects.filter(user=user, movie=movie).exclude(pk__in=ours.values("pk")).exists():
        for entry in ours:
            retract(entry)
    else:
        unlog_movie(user, movie)
    return InboxEvent.PROCESSED, _("Taken back off your watched films.")


def _take_back_subject(user, subject, prefix):
    watches = TvWatch.objects.filter(user=user, **{subject_field(subject): subject})
    ours = watches.filter(source=SOURCE_JELLYFIN, source_ref__startswith=prefix)
    if not ours.exists():
        return InboxEvent.IGNORED, _("Nothing this connection logged for that is on record.")
    # All four writes or none. What decides whether there is anything to do here
    # is whether our own marks are still standing, and the first of these takes
    # that away: a run that stopped after it would be read again, find nothing of
    # ours left, and answer that this connection had written nothing — leaving the
    # episodes it swept in ticked off for good under a standing nobody holds.
    with transaction.atomic():
        for entry in ours:
            retract(entry)
        # The episodes a mark of ours swept in go with it, and only those. They
        # carry this connection's name and no reference of their own — one
        # reference names one item on the far side, and the constraint that makes
        # a replay land on the row it already wrote would not let a season's worth
        # of episodes share it — so the name is what they are found by, and what
        # somebody ticked here by hand has another name and stays.
        clear_ticks_from(user, subject, SOURCE_JELLYFIN)
        if not isinstance(subject, TvEpisode) and not watches.exists():
            # Nothing of the member's is left standing on it, so the standing they
            # were put at by this connection goes too. With a viewing of their own
            # still there, it is theirs and is left alone — and an episode holds no
            # standing of its own in the first place, only the count above it.
            clear_progress(user, subject)
        # Where the member stands is counted from the viewings underneath, so it
        # has to be counted again the moment one of them stops counting.
        recompute_progress(user, subject)
    return InboxEvent.PROCESSED, _("Taken back off your watched list.")


def _grade(user, subject, watch):
    """Fill a grade in, and never replace one.

    The rule an import already promises, held to here for the same reason: what
    somebody typed on this server outranks what another one says about them. A
    media server is not even a person — a grade can arrive from whoever had the
    remote — so a title already graded here keeps the grade it has, and the row
    says so rather than saying nothing.

    A grade is also not a viewing. Nothing is logged from one: a member with
    nothing here to put it on is told that, instead of having an evening invented
    for them out of a star rating.
    """
    if isinstance(subject, Movie):
        return _grade_film(user, subject, watch)
    return _grade_subject(user, subject, watch)


def _grade_film(user, movie, watch):
    entry = logged_entry(movie, user)
    if entry is None:
        return InboxEvent.IGNORED, _("There is nothing logged here to put that rating on.")
    if entry.rating is not None:
        return InboxEvent.IGNORED, _("You had already graded that here, so your grade stands.")
    entry.rating = watch.rating
    entry.save(update_fields=["rating"])
    return InboxEvent.PROCESSED, _("Added the rating you had not recorded.")


def _grade_subject(user, subject, watch):
    entry = logged_watch(subject, user)
    if entry is None:
        return InboxEvent.IGNORED, _("There is nothing logged here to put that rating on.")
    if entry.rating is not None:
        return InboxEvent.IGNORED, _("You had already graded that here, so your grade stands.")
    # Through the fill-only path an import uses, which is where this promise is
    # already written down, and which knows to take a graded episode out of the
    # run it was ticked in so that it can answer for itself.
    set_watched(user, subject, rating=watch.rating, fill_only=True)
    return InboxEvent.PROCESSED, _("Added the rating you had not recorded.")
