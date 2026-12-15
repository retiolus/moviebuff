"""Run an import's two long steps off the request cycle, a batch at a time.

A long task dies to a deploy: each run queues the next and skips settled items.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from celery import shared_task
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone, translation
from django.utils.functional import lazy
from django.utils.translation import gettext_lazy as _

from connectors.media_server import UnreachableServer
from connectors.plex_connector import SignInLapsed
from imports import decisions, plex, services
from imports.models import (
    LAST_LOOK,
    READ_DEADLINE,
    SIGN_IN_DEADLINE,
    ImportJob,
    PlexSignIn,
)
from moviebuff.refusals import said
from moviebuff.time_zones import counting_days_for
from users.models import Restriction, language_of
from users.selectors_restrictions import is_held_back

# One retry, well after the first: TMDB or the correspondence table being down lasts longer than
# ten seconds.
MAX_RETRY = 1
RETRY_DELAY = 300

# Small so a lost run costs seconds; the anime correspondence table (7 MB) is read once per run.
SCAN_BATCH = 25
APPLY_BATCH = 25

# The last look at a PIN reads on until Plex forgets it (thirty minutes), a little past.
LAST_TRIES = 8
LAST_WAIT = 20

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=MAX_RETRY)
def scan_import(self, job_id, language=None):
    """Look up a batch of titles, and queue the next batch if any are left."""
    _run(self, job_id, services.scan, SCAN_BATCH, scan_import, language, ImportJob.SCANNING)
    _write_unreviewed(job_id, language)


@shared_task(bind=True, max_retries=MAX_RETRY)
def apply_import(self, job_id, language=None):
    """Write a batch of the items the member kept, and queue the next."""
    _run(self, job_id, services.apply, APPLY_BATCH, apply_import, language, ImportJob.APPLYING)


def _run(task, job_id, step, batch, again, language, running):
    job = ImportJob.objects.select_related("user__userprofile").filter(pk=job_id).first()
    if job is None:
        # The member deleted the import while it was queued, which is an answer.
        return
    # A retry follows its own failure; one finding the job going again is stale.
    if not _claim(job, running, retried=bool(task.request.retries)):
        return
    # What a step writes is read later on the member's pages: in the language the
    # page that started it was read in, else the one they chose, and in their days.
    with translation.override(language or language_of(job.user)), counting_days_for(job.user):
        _run_step(task, job, step, batch, again, language)


def _write_unreviewed(job_id, language) -> None:
    """Write at once what the scan of an unreviewed import ticked."""
    job = ImportJob.objects.filter(pk=job_id, state=ImportJob.REVIEW, unreviewed=True).first()
    if job is not None and decisions.start_writing(job):
        queue_apply(job, language)


def _run_step(task, job, step, batch, again, language):
    # A guest's account is hidden, and imports all the same: it is there for nothing else.
    if is_held_back(job.user_id, but=(Restriction.GUEST,)):
        # A frozen or suspended account may not act: left failed, not retried.
        fail(job, _("Your account is held back by the moderators, so nothing more was imported."))
        return
    try:
        left = step(job, limit=batch)
    except Exception as error:
        # Written to the job before the worker is told, so the job is legible either way.
        if not fail(job, error):
            logger.info("Import %s discarded while a batch ran", job.pk, exc_info=True)
            return
        raise task.retry(exc=error, countdown=RETRY_DELAY) from error
    if left:
        again.delay(job.pk, language)


def _claim(job, running, *, retried: bool) -> bool:
    """Hold the job for a step about to run, from its own state or, for a retry, its failure.

    A run arriving late, a retry after the member moved on or finished, does nothing.
    """
    states = [ImportJob.FAILED] if retried else [running, ImportJob.FAILED]
    # A failed import comes back only while the member has no other one open.
    other_open = (
        ImportJob.objects.filter(user_id=OuterRef("user_id"))
        .exclude(pk=OuterRef("pk"))
        .exclude(state__in=[ImportJob.DONE, ImportJob.FAILED])
    )
    claimed = (
        ImportJob.objects.filter(pk=job.pk, state__in=states)
        .filter(Q(state=running) | ~Exists(other_open))
        .update(state=running)
    )
    if claimed:
        job.state = running
    return bool(claimed)


def fail(job, error) -> bool:
    """Leave the job saying what went wrong, in something a member can read; False if it is gone."""
    job.state = ImportJob.FAILED
    job.last_error = str(error)[:500]
    return bool(
        ImportJob.objects.filter(pk=job.pk).update(
            state=job.state, last_error=job.last_error, updated_at=timezone.now()
        )
    )


def queue_scan(job, language=None) -> bool:
    """Hand a fresh job to the worker, to write in ``language``. Says whether it got there."""
    return _queue(scan_import, job, language)


def queue_apply(job, language=None) -> bool:
    """Hand an approved job to the worker, to write in ``language``. Says whether it got there."""
    return _queue(apply_import, job, language)


def _queue(task, job, language) -> bool:
    """Send the task, and leave the job legible if the broker is out.

    Never run inline: a request may not make remote calls.
    """
    try:
        task.delay(job.pk, language)
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        fail(job, _("MovieBuff could not start the import. Try again in a moment."))
        job.last_error = f"{job.last_error} ({error})"[:500]
        job.save(update_fields=["last_error", "updated_at"])
        return False
    return True


@shared_task(acks_late=True, reject_on_worker_lost=True)
def pull_plex(sign_in_id):
    """Read a member's Plex, file it as an import, and leave nothing armed.

    Never retried: the PIN is spent before anything is read.
    """
    sign_in = PlexSignIn.objects.select_related("user").filter(pk=sign_in_id).first()
    if sign_in is not None and sign_in.started_at is not None and not sign_in.is_reading:
        # Reached only past its deadline: nothing else will end it, and the token is on the row.
        plex.end(sign_in, error=_cut_short(sign_in))
        return
    if sign_in is None or not sign_in.is_reading:
        # A copy of an older job, arriving after the member opened another sign-in.
        return
    if is_held_back(sign_in.user_id, but=(Restriction.GUEST,)):
        plex.end(
            sign_in,
            error=_written_for(
                sign_in.user,
                _("Your account is held back by the moderators, so your Plex was not read."),
            ),
        )
        return
    try:
        token = plex.claim(sign_in)
    except plex.NothingArmed:
        # Another run holds it, or died with it: `end_plex_reading` ends it at the deadline.
        return
    # From the claim, not the queueing: a worker slow to start must not lose the token mid-read.
    schedule_reading_end(sign_in)
    error = ""
    try:
        with counting_days_for(sign_in.user):
            job, missed = plex.pull(sign_in, token)
    except plex.NothingRead as nothing:
        error = " ".join(_missed(sign_in.user, *each) for each in nothing.missed) or (
            _written_for(sign_in.user, _("Your Plex could not be read. %(reason)s"), _why(nothing))
        )
    except (UnreachableServer, services.UnreadableExport) as refusal:
        error = _written_for(
            sign_in.user, _("Your Plex could not be read. %(reason)s"), _why(refusal)
        )
    except Exception:
        logger.warning("Plex import %s could not be read", sign_in_id, exc_info=True)
        error = _written_for(sign_in.user, _("Something went wrong here while reading your Plex."))
        raise
    else:
        said = [_missed(sign_in.user, *each) for each in missed]
        job.shortfall = " ".join(line for line in (job.shortfall, *said) if line)
        job.save(update_fields=["shortfall", "updated_at"])
        queue_scan(job)
    finally:
        plex.finish(sign_in, error=error)


def queue_pull_plex(sign_in) -> bool:
    """Hand a Plex reading to the worker. Says whether it got there."""
    try:
        pull_plex.delay(sign_in.pk)
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        logger.warning("Plex import could not be queued: %s", type(error).__name__)
        plex.end(
            sign_in,
            error=_written_for(
                sign_in.user,
                _("MovieBuff could not start that just now, so nothing was kept. Try again."),
            ),
        )
        return False
    return True


def schedule_reading_end(sign_in) -> None:
    """Have a reading ended at its deadline, in case its worker dies with the token in hand."""
    try:
        end_plex_reading.apply_async(
            (sign_in.pk, sign_in.started_at.isoformat()),
            countdown=(READ_DEADLINE + timedelta(minutes=1)).total_seconds(),
        )
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        logger.warning("A Plex reading could not be scheduled to end: %s", type(error).__name__)


@shared_task(acks_late=True, reject_on_worker_lost=True)
def end_plex_reading(sign_in_id, started_at):
    """End a reading still standing at its deadline: its worker died with the token in hand."""
    sign_in = PlexSignIn.objects.select_related("user").filter(pk=sign_in_id).first()
    if sign_in is None or sign_in.started_at is None:
        return
    if sign_in.started_at.isoformat() != started_at:
        return
    plex.end(sign_in, error=_cut_short(sign_in))


def _cut_short(sign_in) -> str:
    return _written_for(sign_in.user, _("Reading your Plex was cut short. Read it again."))


@shared_task(bind=True, max_retries=LAST_TRIES, acks_late=True, reject_on_worker_lost=True)
def end_plex_sign_in(self, sign_in_id, opened_at, last=False):
    """End a sign-in the member left, unless it was read or opened again since ``opened_at``.

    The ``last`` look reads on until the PIN is approved or Plex forgets it.
    """
    sign_in = PlexSignIn.objects.select_related("user").filter(pk=sign_in_id).first()
    if sign_in is None or sign_in.opened_at is None or sign_in.started_at is not None:
        return
    if sign_in.opened_at.isoformat() != opened_at:
        return
    if last and self.request.retries < LAST_TRIES:
        try:
            approved = plex.approved(sign_in)
        except SignInLapsed:
            approved = True
        except UnreachableServer:
            # Plex out of reach for now: look again, the PIN may still be approved.
            approved = False
        if not approved:
            raise self.retry(countdown=LAST_WAIT)
    plex.end(sign_in)


def schedule_end(sign_in, *, last: bool = False) -> None:
    """Have a sign-in ended once its time is up, in case the member walks away.

    Called while a page is drawn: nothing that goes wrong here may reach it.
    """
    countdown = LAST_LOOK if last else SIGN_IN_DEADLINE + timedelta(minutes=1)
    try:
        end_plex_sign_in.apply_async(
            (sign_in.pk, sign_in.opened_at.isoformat(), last), countdown=countdown.total_seconds()
        )
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        logger.warning("A Plex sign-in could not be scheduled to end: %s", type(error).__name__)


def queue_end(sign_in) -> None:
    """End a sign-in the member gave up on, here if the worker cannot be reached."""
    # Closed at once: the member is not sent back to a sign-in the waiting end will take.
    closed = sign_in.opened_at - SIGN_IN_DEADLINE
    PlexSignIn.objects.filter(pk=sign_in.pk, opened_at=sign_in.opened_at).update(opened_at=closed)
    sign_in.opened_at = closed
    try:
        end_plex_sign_in.delay(sign_in.pk, closed.isoformat())
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        logger.warning("A Plex sign-in could not be queued to end: %s", type(error).__name__)
        plex.end(sign_in)


def _missed(user, name, refusal, partly) -> str:
    """Say what could not be read off the member's Plex, and how much of it."""
    reason = _why(refusal)
    if name == plex.WATCHLIST and partly:
        return _written_for(
            user, _("Your watchlist was only partly read: it holds more than can be read at once.")
        )
    if name == plex.ACCOUNT and partly:
        return _written_for(
            user,
            _("Your Plex history, ratings and reviews were only partly read: %(reason)s"),
            reason,
        )
    if name == plex.WATCHLIST:
        return _written_for(user, _("Your watchlist could not be read: %(reason)s"), reason)
    if name == plex.ACCOUNT:
        return _written_for(
            user, _("Your Plex history, ratings and reviews could not be read: %(reason)s"), reason
        )
    if name == plex.CATALOGUE:
        return _written_for(
            user, _("Some titles will be looked for by name only: %(reason)s"), reason
        )
    if partly:
        return _written_for(user, _("%(server)s was only partly read: %(reason)s"), reason, name)
    return _written_for(user, _("%(server)s could not be read: %(reason)s"), reason, name)


def _why(refusal):
    """Why a reading stopped, worded only once the member's language is known."""
    if isinstance(refusal, UnreachableServer):
        return lazy(said, str)(refusal)
    return str(refusal)


def _written_for(user, sentence, reason="", server="") -> str:
    """Render a sentence in the member's language: there is no request to take it from."""
    with translation.override(language_of(user)):
        return str(sentence) % {"reason": reason, "server": server}
