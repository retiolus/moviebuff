"""Writing the moderation log, and letting go of what it no longer needs to keep."""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from moviebuff.logs import log_evt

from ..models import ModerationAction

# Long enough to answer for a decision that is contested, and no longer: past it
# an entry keeps what was done and when, and forgets by whom and to whom.
DEFAULT_RETENTION_DAYS = 3 * 365


def record(
    *, by, kind: str, target_label: str, target_ref: str = "", data: dict | None = None
) -> ModerationAction:
    """Add one line to the log, inside the transaction of the change it records.

    Called by the services that make the change and by nothing else, so a line
    exists exactly when the change does: a change that fails rolls its line
    back with it.
    """
    return ModerationAction.objects.create(
        by=by,
        by_label=by.get_username() if by is not None else "",
        kind=kind,
        target_label=target_label[:255],
        target_ref=target_ref[:500],
        data=data or {},
    )


def anonymise_old_actions(*, now=None) -> int:
    """Strip who and to whom from the lines older than the retention period."""
    days = getattr(settings, "MODERATION_LOG_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)
    cutoff = (now or timezone.now()) - timedelta(days=days)
    count = (
        ModerationAction.objects.filter(created_at__lt=cutoff)
        .exclude(by__isnull=True, by_label="", target_label="", target_ref="", data={})
        .update(by=None, by_label="", target_label="", target_ref="", data={})
    )
    if count:
        log_evt("moderation.log.anonymised", count=count)
    return count
