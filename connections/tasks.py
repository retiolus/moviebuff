"""Understanding an event after the answer has already gone back.

A media server is owed a reply in milliseconds and this server owes it nothing
else. Working out what one of its events meant is another matter entirely: a
title nobody here holds is a call to TMDB, a series nobody has opened is several,
and a request may make none of them. So the hook stores what arrived and this is
what reads it, out of band, where taking a second is nobody's problem.

One event is one run, which is the difference from :mod:`imports.tasks` next
door. An import is six hundred titles and is cut into batches so that losing a
run costs seconds; there is nothing here to cut. What the two share is the rule
about the broker: a request never waits on it, and a queue that is out leaves the
event on record rather than dropping it, because the member's viewing is not this
server's to lose while its own plumbing is down.

The backfill runs from here too, for the same reason and under an extra
constraint. It is fifty requests to an address somebody outside this server
chose, so it cannot happen in a request; and it needs a credential, which cannot
be a task argument, because an argument is written to the broker and read by
everything that ever copies it. So :func:`pull_library` is handed a primary key
and lifts the credential off the member's own row, where
:func:`connections.services.arm_backfill` left it seconds earlier. That is also
why it is the one task here that is never retried: by the time it has failed,
there is nothing left to try again with. A message handed back by the broker
because the worker holding it died is not a retry in that sense and is welcome —
it is the only thing that finishes what a killed run started — and the run that
turns out to have lost the credential to another simply stops, because the fetch
it came for is one somebody else is already doing.
"""

from __future__ import annotations

import logging

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.utils import translation
from django.utils.functional import lazy
from django.utils.translation import gettext_lazy as _

from connections import ingest, links, preparing, refusals, services
from connections.models import InboxEvent, MediaServerConnection
from connectors.media_server import UnreachableServer
from imports import tasks as import_tasks
from imports.services import UnreadableExport
from tv.models import TvShow
from tv.services.catalogue import TmdbUnreachable, ensure_season
from users.selectors_restrictions import is_held_back

# Twice, and well apart. What makes reading an event fail is TMDB being out or
# the database going away, and neither is over in ten seconds; what makes it fail
# for good is a body that will never parse, and that one is settled on the first
# attempt rather than retried at all.
MAX_RETRY = 2
RETRY_DELAY = 300

# Acknowledged once the work is done rather than when the message arrives, the
# way :data:`fedi.tasks.KILLED_MEANS_UNDONE` is and for the same reason: a worker
# killed by a deploy, a restart or a memory limit hands the message back to the
# broker instead of taking it to the grave. Both tasks below can be handed the
# same message twice without harm — an event already settled is left as it is,
# and a backfill whose credentials another run has taken finds nothing to spend —
# and both lose something a member cannot get back if the message is dropped: a
# viewing nobody here ever heard about, or a row left armed and saying "fetching"
# with nothing fetching. Neither is this server's to lose that way.
KILLED_MEANS_UNDONE = {"acks_late": True, "reject_on_worker_lost": True}

# Read this long after arrival: a season marked played sends one event per episode, all
# of which must be in before the first is read, so that they make one post.
BURST_WAIT = 30

# TMDB's editors do not publish a numbering often enough to ask more than this.
CROSSING_EVERY = 24 * 60 * 60

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=MAX_RETRY, **KILLED_MEANS_UNDONE)
def process_event(self, event_id):
    """Read one stored event and settle it, leaving it legible if that could not be done."""
    event = (
        InboxEvent.objects.select_related("connection", "connection__user")
        .filter(pk=event_id)
        .first()
    )
    if event is None:
        # The member deleted the connection while this was queued, which is an
        # answer: everything it ever sent went with it.
        return
    try:
        ingest.process(event)
    except Exception as error:
        # Whatever went wrong is theirs to read, so it is written on the event
        # before the worker is told, and the panel is legible either way.
        fail(event, error)
        raise self.retry(exc=error, countdown=RETRY_DELAY) from error


def fail(event, error):
    """Leave the event saying what went wrong, and counting how often it has.

    Left as failed rather than as settled, deliberately: a failure is the one
    state :func:`connections.ingest.process` will read again, so the retry this
    schedules — and a message the broker hands back when a worker dies holding
    it — both still have something to work on. Nothing on the panel re-reads an
    event, and nothing should: an event a member could press at is one they have
    to be told how to judge, and what they can actually act on is the connection
    itself.

    What the row carries is a sentence, and what the log carries is the fault.
    An exception's own text is written for whoever wrote the code — a hostname,
    a query, whatever the library that raised it thought worth saying — and this
    column is read by a member on their settings page and by an admin in a table
    neither of them can redact. Nothing is lost by keeping the two apart: the
    detail is in the log, where failures are debugged from anyway.
    """
    logger.warning(
        "Media server event %s could not be read: %s", event.pk, type(error).__name__, exc_info=True
    )
    event.status = InboxEvent.FAILED
    event.outcome = str(_("Something went wrong here while reading that event."))[:255]
    event.retry_count += 1
    event.save(update_fields=["status", "outcome", "retry_count", "updated_at"])


def queue_event(event) -> bool:
    """Hand an event to the worker. Says whether it got there.

    Never run inline instead. Reading one event can mean several calls across the
    internet, and the caller is a webhook whose sender is holding a socket open —
    a hook that hangs until gunicorn gives up on it is one the media server marks
    failed and floods this server with retries of.

    An event that could not be queued keeps its received state on purpose. Nothing
    has been decided about it, so nothing should be recorded as decided; it says
    in the panel that the server could not take it in just now, and the next event
    that does reach the worker takes it along — see
    :func:`connections.ingest._catch_up`, which reads exactly the sentence
    written here and nothing else, so an event still waiting its turn on a working
    queue is never mistaken for one nothing took.
    """
    try:
        process_event.apply_async((event.pk,), countdown=BURST_WAIT)
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        logger.warning(
            "Media server event %s could not be queued: %s",
            event.pk,
            type(error).__name__,
            exc_info=True,
        )
        event.outcome = str(
            _("This server could not read it just now, so it is kept to be read again.")
        )[:255]
        event.save(update_fields=["outcome", "updated_at"])
        return False
    return True


@shared_task(bind=True, max_retries=MAX_RETRY, **KILLED_MEANS_UNDONE)
def name_title(self, connection_id, event_pk, tmdb_id):
    """Keep the film or series a member named, which may mean fetching it from TMDB."""
    connection = (
        MediaServerConnection.objects.select_related("user").filter(pk=connection_id).first()
    )
    if connection is None or is_held_back(connection.user_id):
        return
    item = links.item_holding(connection, event_pk)
    if item is None:
        return
    name = links.link_film if item.watch.is_movie else links.link_series
    try:
        name(connection=connection, event_pk=event_pk, tmdb_id=tmdb_id)
    except TmdbUnreachable as error:
        raise self.retry(exc=error, countdown=RETRY_DELAY) from error


@shared_task(bind=True, max_retries=MAX_RETRY, **KILLED_MEANS_UNDONE)
def keep_title(self, connection_id, event_pk):
    """Write a title held back by the entry rules that the member said yes to."""
    connection = (
        MediaServerConnection.objects.select_related("user").filter(pk=connection_id).first()
    )
    if connection is None or is_held_back(connection.user_id):
        return
    try:
        links.keep_held(connection=connection, event_pk=event_pk)
    except TmdbUnreachable as error:
        raise self.retry(exc=error, countdown=RETRY_DELAY) from error


def queue_keeping(connection, event_pk) -> bool:
    """Hand a member's yes to the worker. Says whether it got there."""
    try:
        keep_title.delay(connection.pk, event_pk)
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        logger.warning("A title could not be queued: %s", type(error).__name__, exc_info=True)
        return False
    return True


@shared_task(**KILLED_MEANS_UNDONE)
def open_season(show_pk, season_number):
    """Bring in a season a member is choosing from and nobody has read yet."""
    show = TvShow.objects.filter(pk=show_pk).first()
    if show is not None:
        ensure_season(show, season_number)


@shared_task(**KILLED_MEANS_UNDONE)
def cross_waiting(connection_id):
    """Look again for where the episodes waiting on a connection belong."""
    connection = MediaServerConnection.objects.filter(pk=connection_id).first()
    if connection is None or is_held_back(connection.user_id):
        return
    try:
        preparing.cross_what_waits(connection)
    except TmdbUnreachable as error:
        logger.warning(
            "Could not look up what waits on connection %s: %s",
            connection.pk,
            type(error).__name__,
        )
        _forget_the_crossing_asked_for(connection.pk)


def queue_crossing(connection) -> None:
    """Ask for that once a day at most, however often the panel is looked at.

    Called while a page is drawn, so nothing that goes wrong here may reach it.
    """
    try:
        if cache.add(_crossing_asked_for(connection.pk), 1, CROSSING_EVERY):
            cross_waiting.delay(connection.pk)
    except Exception as error:  # noqa: BLE001 - whatever the cache or the broker raises when out
        logger.warning("A crossing could not be queued: %s", type(error).__name__, exc_info=True)
        _forget_the_crossing_asked_for(connection.pk)


def _crossing_asked_for(connection_id) -> str:
    return f"connections:crossing:{connection_id}"


def _forget_the_crossing_asked_for(connection_id) -> None:
    """Let the next look at the panel ask again, since this one came to nothing."""
    try:
        cache.delete(_crossing_asked_for(connection_id))
    except Exception as error:  # noqa: BLE001 - whatever the cache raises when out
        logger.warning("A crossing was left marked: %s", type(error).__name__, exc_info=True)


def queue_opening(show, season_number) -> None:
    """Ask for a season to be read. A page saying "not yet" is fine if this fails."""
    try:
        open_season.delay(show.pk, season_number)
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        logger.warning("A season could not be queued: %s", type(error).__name__, exc_info=True)


def queue_naming(connection, event_pk, tmdb_id) -> bool:
    """Hand a member's answer to the worker. Says whether it got there."""
    try:
        name_title.delay(connection.pk, event_pk, tmdb_id)
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        logger.warning("A title could not be queued: %s", type(error).__name__, exc_info=True)
        return False
    return True


@shared_task(**KILLED_MEANS_UNDONE)
def pull_library(connection_id):
    """Fetch one member's library, file it as an import, and leave nothing armed.

    Never retried, and the credential is the reason rather than a policy choice.
    :func:`connections.services.spend_credentials` wipes the key from the row
    before the first byte leaves this server, so a second attempt would hold the
    address and nothing to open it with — fifty requests to be refused fifty
    times. What answers a failed fetch is the member pressing the button again,
    which puts a key back, and which the panel says in as many words.

    The ``finally`` is not tidiness either. A worker killed by a deploy in the
    middle of a fetch would otherwise leave a panel claiming to be fetching
    something nothing is fetching, with no button to press and no way for a
    member to tell the difference.

    Which is also why it is conditional. This can be running twice over the same
    row — a member pressing twice, or a broker handing back the copy of a job
    whose worker died — and only one of the two ever gets the credential off it.
    The other has fetched nothing, filed nothing and has nothing to report, and
    the row it would be clearing is the row the run that won is still working
    from: disarming it would tell a member their fetch had finished while it was
    still going.
    """
    connection = (
        MediaServerConnection.objects.select_related("user").filter(pk=connection_id).first()
    )
    if connection is None:
        # The member deleted the connection while this was queued, which is an
        # answer: the credential they armed went with the row.
        return
    if is_held_back(connection.user_id):
        # Nothing is fetched for a member who may not act; the credential is wiped
        # all the same, so that it is not left armed until they may.
        services.finish_backfill(
            connection,
            error=_written_for(
                connection,
                _("Your account is held back by the moderators, so your library was not read."),
            ),
        )
        return
    reason = ""
    # Whether this run is the one that took the credential, and so the one whose
    # business the armed state on the row is.
    ours = True
    try:
        job = services.pull(connection)
    except services.NothingArmed:
        ours = False
    except (UnreachableServer, UnreadableExport) as error:
        reason = _refusal(connection, error)
    except Exception:
        logger.warning(
            "Library backfill for connection %s could not be read", connection_id, exc_info=True
        )
        reason = _went_wrong(connection)
        raise
    else:
        import_tasks.queue_scan(job)
    finally:
        if ours:
            services.finish_backfill(connection, error=reason)


def queue_pull(connection) -> bool:
    """Hand a backfill to the worker. Says whether it got there.

    Never run inline instead. A library is up to fifty requests to an address a
    member typed, with a minute's deadline on the whole of it, and gunicorn gives
    up on a request well before that — the member would get a proxy's error page
    for a fetch that carried on without anybody to hand the result to.

    A backfill that could not be queued is disarmed rather than left waiting. The
    credential on the row is meant to exist for the seconds a queue takes, and a
    broker that is out turns those seconds into however long it stays out; better
    to wipe it and say so, since pressing the button again is the whole of the
    remedy and costs a member nothing.
    """
    try:
        pull_library.delay(connection.pk)
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        logger.warning(
            "Library backfill for connection %s could not be queued: %s",
            connection.pk,
            type(error).__name__,
            exc_info=True,
        )
        services.finish_backfill(
            connection,
            error=_written_for(
                connection,
                _("This server could not start that just now, so nothing was kept. Try again."),
            ),
        )
        return False
    return True


def _refusal(connection, error) -> str:
    """Say why a fetch stopped, in something the member can act on.

    Worded only once the member's language is active, since the connector hands
    over a reason and never a sentence.
    """
    if isinstance(error, UnreachableServer):
        return _written_for(connection, lazy(refusals.said, str)(error))
    # An unreadable answer already raises one of this server's own sentences, so
    # there is nothing to wrap it in — resolving it is the whole of the work.
    return _written_for(connection, error)


def _went_wrong(connection) -> str:
    """Say that a fetch broke here, without handing a member somebody's traceback.

    Same split as :func:`fail` above: the fault goes to the log, where failures
    are debugged from, and the row carries a sentence a member reads on their own
    settings page. An exception's own text names a host, a query, a library — none
    of it theirs, and none of it redactable once written to a column.
    """
    return _written_for(connection, _("Something went wrong here while reading your library."))


def _written_for(connection, sentence, **parts) -> str:
    """Render a sentence in the language the member reads their panel in.

    Under an override rather than off a request, because there is no request: the
    page this was pressed on closed a minute ago, and the language active in a
    worker is whatever the last job left behind. A member who chose nothing gets
    this server's own language, which is what their pages are drawn in too.
    """
    profile = getattr(connection.user, "userprofile", None)
    language = getattr(profile, "language", "") or settings.LANGUAGE_CODE
    with translation.override(language):
        return str(sentence) % parts if parts else str(sentence)
