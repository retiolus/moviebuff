"""Understanding an event after the answer has already gone back.

One event is one run; :func:`pull_library` is never retried (its credential is wiped first).
"""

from __future__ import annotations

import logging

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.utils import translation
from django.utils.functional import lazy
from django.utils.translation import gettext_lazy as _

from connections import ingest, links, plex, preparing, services
from connections.models import InboxEvent, MediaServerConnection
from connectors.media_server import UnreachableServer
from connectors.plex_connector import SignInLapsed
from imports import tasks as import_tasks
from imports.services import UnreadableExport
from moviebuff import refusals
from moviebuff.time_zones import counting_days_for
from tv.models import TvShow
from tv.services.catalogue import TmdbUnreachable, ensure_season
from users.models import Restriction
from users.selectors_restrictions import is_held_back

# Twice, and well apart: failures are TMDB or the database being out; a body that never parses is
# settled on the first attempt.
MAX_RETRY = 2
RETRY_DELAY = 300

# Acknowledged after the work, like :data:`fedi.tasks.KILLED_MEANS_UNDONE`: a killed worker hands
# the message back, and both tasks tolerate a second delivery.
KILLED_MEANS_UNDONE = {"acks_late": True, "reject_on_worker_lost": True}

# Read long after arrival: a season marked played sends one event per episode, all in before the
# first is read.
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
        # The member deleted the connection while this was queued: its events went with it.
        return
    try:
        with counting_days_for(event.connection.user):
            ingest.process(event)
    except Exception as error:
        # Written on the event before the worker is told, so the panel is legible either way.
        fail(event, error)
        raise self.retry(exc=error, countdown=RETRY_DELAY) from error


def fail(event, error):
    """Leave the event saying what went wrong, and counting how often it has.

    The row holds a sentence, the log the fault: exception text must not reach a settings page.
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

    Never inline; an unqueued event keeps its sentence for :func:`connections.ingest._catch_up`.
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
        event.outcome = str(_("It could not be handled just now, so it will be tried again."))[:255]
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
        with counting_days_for(connection.user):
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
        with counting_days_for(connection.user):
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
    connection = (
        MediaServerConnection.objects.select_related("user").filter(pk=connection_id).first()
    )
    if connection is None or is_held_back(connection.user_id):
        return
    try:
        with counting_days_for(connection.user):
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

    Called while a page is drawn: nothing here may raise.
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

    Never retried; only the run that took the credential disarms, or the panel lies.
    """
    connection = (
        MediaServerConnection.objects.select_related("user").filter(pk=connection_id).first()
    )
    if connection is None:
        # The member deleted the connection while this was queued: the credential went with the row.
        return
    # A guest's account reads a library once: that is what it is for.
    if is_held_back(connection.user_id, but=(Restriction.GUEST,)):
        # Nothing is fetched for a member who may not act; the credential is still wiped.
        services.finish_backfill(
            connection,
            error=_written_for(
                connection,
                _("Your account is held back by the moderators, so your library was not read."),
            ),
        )
        return
    reason = ""
    # Whether this run took the credential, and so owns the armed state.
    ours = True
    try:
        with counting_days_for(connection.user):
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

    Never inline (outlasts gunicorn); unqueued, it is disarmed so the key does not wait.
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
                _("MovieBuff could not start that just now, so nothing was kept. Try again."),
            ),
        )
        return False
    return True


def _refusal(connection, error) -> str:
    """Say why a fetch stopped, in something the member can act on.

    Worded once the member's language is active: the connector hands over a reason, not a sentence.
    """
    if isinstance(error, UnreachableServer):
        return _written_for(connection, lazy(refusals.said, str)(error))
    # An unreadable answer already raises one of this server's own sentences.
    return _written_for(connection, error)


def _went_wrong(connection) -> str:
    """Say that a fetch broke here, without handing a member somebody's traceback.

    The fault goes to the log; an exception's text (host, query) must not be written to a column.
    """
    return _written_for(connection, _("Something went wrong here while reading your library."))


def _written_for(connection, sentence, **parts) -> str:
    """Render a sentence in the language the member reads their panel in.

    There is no request in a worker: the active language is whatever the last job left behind.
    """
    profile = getattr(connection.user, "userprofile", None)
    language = getattr(profile, "language", "") or settings.LANGUAGE_CODE
    with translation.override(language):
        return str(sentence) % parts if parts else str(sentence)


# The member may be sent back a moment before plex.tv knows the PIN was approved.
LINK_TRIES = 6
LINK_WAIT = 5

# The last look reads on until Plex says the PIN lapsed (thirty minutes), a few minutes past.
LAST_TRIES = 12
LAST_WAIT = 20


@shared_task(bind=True, max_retries=max(LINK_TRIES, LAST_TRIES), **KILLED_MEANS_UNDONE)
def link_plex(self, connection_id, opened, patient=True):
    """Spend the PIN a member approved, and write or remove their Plex webhook.

    ``opened`` names the sign-in; not ``patient``: the last look, for a member who never came back.
    """
    connection = (
        MediaServerConnection.objects.select_related("user").filter(pk=connection_id).first()
    )
    if connection is None or not connection.pull_secret:
        return
    if connection.pull_code_at is None or connection.pull_code_at.isoformat() != opened:
        return
    if not patient and not self.request.retries and not plex.arm(connection):
        # The member's own run is reading this PIN: one device, one run at a time.
        return
    try:
        token = plex.read_pin(connection)
    except UnreachableServer as error:
        if not isinstance(error, SignInLapsed) and self.request.retries < _tries(patient):
            raise self.retry(countdown=_wait(patient)) from error
        # A PIN gone by the last look was never approved, which needs no sentence.
        lapsed_unseen = isinstance(error, SignInLapsed) and not patient
        plex.finish(connection, error="" if lapsed_unseen else _refusal(connection, error))
        return
    if not token:
        if self.request.retries < _tries(patient):
            raise self.retry(countdown=_wait(patient))
        if patient:
            # Plex keeps the PIN open: the last look still reads a late approval.
            said = _("Plex did not say you approved it, so sign in again.")
            plex.wait_on(connection, error=_written_for(connection, said))
        else:
            plex.finish(connection)
        return
    try:
        plex.spend(connection)
    except plex.NothingToSpend:
        plex.end(connection, token)
        return
    reason = ""
    try:
        if is_held_back(connection.user_id):
            reason = _written_for(
                connection,
                _("Your account is held back by the moderators, so Plex was not linked."),
            )
            plex.end(connection, token)
        else:
            plex.apply(connection, token)
    except UnreachableServer as error:
        reason = _refusal(connection, error)
    finally:
        plex.finish(connection, error=reason)


def _tries(patient) -> int:
    return LINK_TRIES if patient else LAST_TRIES


def _wait(patient) -> int:
    return LINK_WAIT if patient else LAST_WAIT


def queue_link(connection, *, patient=True) -> bool:
    """Send a worker to the PIN now, or for its last look. Says whether it got there."""
    opened = connection.pull_code_at.isoformat()
    try:
        if patient:
            link_plex.delay(connection.pk, opened)
        else:
            link_plex.apply_async(
                (connection.pk, opened, False), countdown=int(plex.LAST_LOOK.total_seconds())
            )
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        logger.warning(
            "Plex link for connection %s could not be queued: %s",
            connection.pk,
            type(error).__name__,
            exc_info=True,
        )
        return False
    return True
