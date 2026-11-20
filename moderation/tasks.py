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
def decision_mailed(sent, decision_pk) -> None:
    """Write on a decision that its member's mail server took the letter."""
    from .services.local_accounts import mark_decision_mailed

    mark_decision_mailed(decision_pk, sent=bool(sent))


@shared_task
def age_old_reports() -> dict:
    """Forget the copies of posts, then the names, of reports closed long enough ago."""
    return age_reports()


@shared_task
def purge_remote_account(actor_id: str) -> bool:
    """Forget a suspended account of another server and what it left here."""
    from fedi.services.accounts import purge_account

    return purge_account(actor_id)


@shared_task
def end_due_restrictions() -> int:
    """Clear the limits and freezes whose time has passed; see :func:`lift_due_restrictions`."""
    from .services.local_endings import lift_due_restrictions

    return lift_due_restrictions()


@shared_task
def erase_suspended_accounts() -> int:
    """Erase the accounts whose suspension ran out; see :func:`erase_due_suspensions`."""
    from .services.local_endings import erase_due_suspensions

    return erase_due_suspensions()


@shared_task
def watch_health() -> dict:
    """Alert the staff to what went wrong on the health page; see :mod:`.services.health_watch`."""
    from .services.health_watch import watch_health as watch

    return watch()


@shared_task
def settle_vanished_alerts() -> int:
    """Settle the staff's alerts whose subject went away with nobody dealing with it."""
    from .services.alerts import settle_vanished_alerts as settle

    return settle()


@shared_task
def check_for_release() -> str:
    """Ask Codeberg about a newer MovieBuff when due; see :func:`check_for_release`."""
    from .services.releases import check_for_release as check

    return check()
