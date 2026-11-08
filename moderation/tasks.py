"""What the moderation app does on a clock."""

from celery import shared_task

from .services.log import anonymise_old_actions
from .services.reports import age_reports


@shared_task
def anonymise_old_moderation_log() -> int:
    """Strip who and to whom from log lines past the retention period."""
    return anonymise_old_actions()


@shared_task
def notice_mailed(sent, notice_pk, kind) -> None:
    """Write on a notice that its sender's mail server took the receipt or the decision."""
    from .services.reports import mark_notice_mailed

    mark_notice_mailed(notice_pk, kind=kind, sent=bool(sent))


@shared_task
def age_old_reports() -> dict:
    """Forget the copies of posts, then the names, of reports closed long enough ago."""
    return age_reports()


@shared_task
def purge_remote_account(actor_id: str) -> bool:
    """Forget a suspended account of another server and what it left here."""
    from fedi.services.accounts import purge_account

    return purge_account(actor_id)
