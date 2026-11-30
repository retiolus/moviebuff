"""Work the site queues for itself, out of band: calendar dates, Wikidata ids, housekeeping."""

import dataclasses
import smtplib

from celery import shared_task
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import caches
from django.core.cache.backends.filebased import FileBasedCache
from django.core.management import call_command

from moviebuff import wikidata_ids
from moviebuff.calendar_freshness import warm
from moviebuff.logs import log_evt

# Tries at one message and the first wait, doubled each time: a mail server in maintenance is back
# within the hour.
MAIL_TRIES = 4
MAIL_RETRY_AFTER = 5 * 60


@shared_task
def warm_calendar_for(user_id, limit):
    user = get_user_model().objects.filter(pk=user_id).first()
    if user is None:
        return {}
    return warm(limit=limit, user=user)


@shared_task
def warm_calendar(limit):
    return warm(limit=limit)


@shared_task
def sweep_wikidata_ids(limit):
    """Ask Wikidata about up to ``limit`` due titles of each kind, as the command does.

    A busy service ends the run rather than holding a worker; what is left stays due.
    """
    return dataclasses.asdict(wikidata_ids.sweep(limit=limit))


@shared_task
def clear_expired_sessions() -> None:
    """Delete the sessions past their end, which Django leaves in the table for ever."""
    call_command("clearsessions")


@shared_task
def forget_expired_cache_entries() -> int:
    """Delete the file cache's entries past their expiry. Returns how many went.

    Per-window counters are never read again, so the file cache never expires them.
    """
    backend = caches["default"]
    if not isinstance(backend, FileBasedCache):
        return 0
    removed = 0
    for path in backend._list_cache_files():
        try:
            with open(path, "rb") as entry:
                removed += backend._is_expired(entry)
        except FileNotFoundError:
            continue
    return removed


@shared_task(bind=True, max_retries=MAIL_TRIES - 1, acks_late=True, reject_on_worker_lost=True)
def send_mail(self, to: str, subject: str, body: str, purpose: str) -> bool:
    """Hand one message to the operator's mail server; retry while it does not answer.

    A refused address is not retried. The log names the purpose and failure, never the address.
    """
    try:
        mail.send_mail(subject, body, None, [to])
    except smtplib.SMTPRecipientsRefused:
        log_evt("mail.refused", level="WARNING", purpose=purpose)
        return False
    except (smtplib.SMTPException, OSError) as exc:
        if self.request.retries >= self.max_retries:
            log_evt("mail.failed", level="WARNING", purpose=purpose, error=type(exc).__name__)
            return False
        raise self.retry(exc=exc, countdown=MAIL_RETRY_AFTER * 2**self.request.retries) from exc
    log_evt("mail.sent", purpose=purpose)
    return True
