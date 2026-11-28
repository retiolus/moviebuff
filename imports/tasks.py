"""Run an import's two long steps off the request cycle, a batch at a time.

A long task dies to a deploy: each run queues the next and skips settled items.
"""

from __future__ import annotations

from celery import shared_task
from django.db.models import Exists, OuterRef, Q
from django.utils import translation
from django.utils.translation import gettext_lazy as _

from imports import services
from imports.models import ImportJob
from users.models import language_of
from users.selectors_restrictions import is_held_back

# One retry, well after the first: TMDB or the correspondence table being down lasts longer than
# ten seconds.
MAX_RETRY = 1
RETRY_DELAY = 300

# Small so a lost run costs seconds; the anime correspondence table (7 MB) is read once per run.
SCAN_BATCH = 25
APPLY_BATCH = 25


@shared_task(bind=True, max_retries=MAX_RETRY)
def scan_import(self, job_id, language=None):
    """Look up a batch of titles, and queue the next batch if any are left."""
    _run(self, job_id, services.scan, SCAN_BATCH, scan_import, language, ImportJob.SCANNING)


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
    # page that started it was read in, else the one they chose.
    with translation.override(language or language_of(job.user)):
        _run_step(task, job, step, batch, again, language)


def _run_step(task, job, step, batch, again, language):
    if is_held_back(job.user_id):
        # A frozen or suspended account may not act: left failed, not retried.
        fail(job, _("Your account is held back by the moderators, so nothing more was imported."))
        return
    try:
        left = step(job, limit=batch)
    except Exception as error:
        # Written to the job before the worker is told, so the job is legible either way.
        fail(job, error)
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


def fail(job, error):
    """Leave the job saying what went wrong, in something a member can read."""
    job.state = ImportJob.FAILED
    job.last_error = str(error)[:500]
    job.save(update_fields=["state", "last_error", "updated_at"])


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
