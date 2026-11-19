"""Run an import's two long steps off the request cycle, a batch at a time.

Looking six hundred titles up means six hundred conversations with TMDB, and
writing them means as many notes; neither belongs in the second a member waits
for a page, and the first is remote HTTP, which a request may never do.

Neither runs as one long task. A task that takes ten minutes is a task a deploy,
a worker restart or a broker hiccup can kill in the middle, and a job left
half-scanned with nothing coming back for it is the worst thing this can do to
somebody — the page says it is working and it never will be again. So each run
takes a batch and queues the next one, and the steps skip what is already
settled: an interruption costs one batch, and the member can always press the
button again.
"""

from __future__ import annotations

from celery import shared_task
from django.utils import translation
from django.utils.translation import gettext_lazy as _

from imports import services
from imports.models import ImportJob
from users.models import language_of
from users.selectors_restrictions import is_held_back

# One retry, well after the first attempt. What makes a scan fail is TMDB or the
# correspondence table being unreachable, and neither is over in ten seconds.
MAX_RETRY = 1
RETRY_DELAY = 300

# How many titles one run works through. Small enough that losing a run costs
# seconds, large enough that the queueing is not most of the cost — the anime
# correspondence table is read once per run, so batches of one would download
# 7 MB apiece.
SCAN_BATCH = 25
APPLY_BATCH = 25


@shared_task(bind=True, max_retries=MAX_RETRY)
def scan_import(self, job_id, language=None):
    """Look up a batch of titles, and queue the next batch if any are left."""
    _run(self, job_id, services.scan, SCAN_BATCH, scan_import, language)


@shared_task(bind=True, max_retries=MAX_RETRY)
def apply_import(self, job_id, language=None):
    """Write a batch of the items the member kept, and queue the next."""
    _run(self, job_id, services.apply, APPLY_BATCH, apply_import, language)


def _run(task, job_id, step, batch, again, language):
    job = ImportJob.objects.select_related("user__userprofile").filter(pk=job_id).first()
    if job is None:
        # The member deleted the import while it was queued, which is an answer.
        return
    # What a step writes is read later on the member's pages: in the language the
    # page that started it was read in, else the one they chose.
    with translation.override(language or language_of(job.user)):
        _run_step(task, job, step, batch, again, language)


def _run_step(task, job, step, batch, again, language):
    if is_held_back(job.user_id):
        # Writing the import is the member acting, which a frozen or suspended
        # account may not. Left failed, not retried: lifted, the member starts again.
        fail(job, _("Your account is held back by the moderators, so nothing more was imported."))
        return
    try:
        left = step(job, limit=batch)
    except Exception as error:
        # Whatever went wrong is the member's to read, so it is written to the
        # job before the worker is told, and the job is legible either way.
        fail(job, error)
        raise task.retry(exc=error, countdown=RETRY_DELAY) from error
    if left:
        again.delay(job.pk, language)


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

    Never run inline instead: a scan is six hundred remote calls, and a request
    may not make one. A job that could not be queued says so and offers to be
    started again, which is a page a member can act on — unlike a request that
    hangs until gunicorn gives up on it.
    """
    try:
        task.delay(job.pk, language)
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        fail(job, _("This server could not start the job. Try again in a moment."))
        job.last_error = f"{job.last_error} ({error})"[:500]
        job.save(update_fields=["last_error", "updated_at"])
        return False
    return True
