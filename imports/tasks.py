"""Run an import's two long steps off the request cycle.

Looking six hundred titles up means six hundred conversations with TMDB, and
writing them means as many notes; neither belongs in the second a member waits
for a page, and the first is remote HTTP, which a request may never do.

Both steps are written so that running them twice on one job is harmless — a
worker restarted mid-list picks the job up and skips what is already settled —
which is what makes retrying, and the member pressing the button again, safe.
"""

from __future__ import annotations

from celery import shared_task
from django.utils.translation import gettext_lazy as _

from imports import services
from imports.models import ImportJob

# One retry, well after the first attempt. What makes a scan fail is TMDB or the
# correspondence table being unreachable, and neither is over in ten seconds.
MAX_RETRY = 1
RETRY_DELAY = 300


@shared_task(bind=True, max_retries=MAX_RETRY)
def scan_import(self, job_id):
    """Look up every title in a job, then leave it waiting for its member."""
    _run(self, job_id, services.scan)


@shared_task(bind=True, max_retries=MAX_RETRY)
def apply_import(self, job_id):
    """Write the items the member kept."""
    _run(self, job_id, services.apply)


def _run(task, job_id, step):
    job = ImportJob.objects.filter(pk=job_id).first()
    if job is None:
        # The member deleted the import while it was queued, which is an answer.
        return
    try:
        step(job)
    except Exception as error:
        # Whatever went wrong is the member's to read, so it is written to the
        # job before the worker is told, and the job is legible either way.
        fail(job, error)
        raise task.retry(exc=error, countdown=RETRY_DELAY) from error


def fail(job, error):
    """Leave the job saying what went wrong, in something a member can read."""
    job.state = ImportJob.FAILED
    job.last_error = str(error)[:500]
    job.save(update_fields=["state", "last_error", "updated_at"])


def queue_scan(job) -> bool:
    """Hand a fresh job to the worker. Says whether it got there."""
    return _queue(scan_import, job)


def queue_apply(job) -> bool:
    """Hand an approved job to the worker. Says whether it got there."""
    return _queue(apply_import, job)


def _queue(task, job) -> bool:
    """Send the task, and leave the job legible if the broker is out.

    Never run inline instead: a scan is six hundred remote calls, and a request
    may not make one. A job that could not be queued says so and offers to be
    started again, which is a page a member can act on — unlike a request that
    hangs until gunicorn gives up on it.
    """
    try:
        task.delay(job.pk)
    except Exception as error:  # noqa: BLE001 - whatever the broker raises when out
        fail(job, _("This server could not start the job. Try again in a moment."))
        job.last_error = f"{job.last_error} ({error})"[:500]
        job.save(update_fields=["last_error", "updated_at"])
        return False
    return True
