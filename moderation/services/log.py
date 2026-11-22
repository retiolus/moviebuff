"""Write the moderation log, and drop what it need not keep."""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from moviebuff.logs import log_evt

from ..models import AccountDecision, Appeal, ModerationAction

# Long enough to answer a contested decision; past it an entry keeps what and when, not by whom or
# to whom.
DEFAULT_RETENTION_DAYS = 3 * 365


def record(
    *, by, kind: str, target_label: str, target_ref: str = "", data: dict | None = None
) -> ModerationAction:
    """Add one line to the log inside the transaction of the change it records.

    Only the services that make the change call it, so a failed change rolls its line back.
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
    """Strip who and to whom from the lines and member decisions past retention.

    A decision keeps what, when and its report; everything naming or quoting someone goes.
    """
    days = getattr(settings, "MODERATION_LOG_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)
    cutoff = (now or timezone.now()) - timedelta(days=days)
    count = (
        ModerationAction.objects.filter(created_at__lt=cutoff)
        .exclude(by__isnull=True, by_label="", target_label="", target_ref="", data={})
        .update(by=None, by_label="", target_label="", target_ref="", data={})
    )
    old = AccountDecision.objects.filter(created_at__lt=cutoff)
    appeals = (
        Appeal.objects.filter(decision__in=old)
        .exclude(text="", answer="", answered_by__isnull=True, answered_by_label="")
        .update(text="", answer="", answered_by=None, answered_by_label="")
    )
    decisions = old.exclude(
        member__isnull=True,
        username="",
        by__isnull=True,
        by_label="",
        reason="",
        rules=[],
        entry={},
    ).update(member=None, username="", by=None, by_label="", reason="", rules=[], entry={})
    if count or decisions or appeals:
        log_evt("moderation.log.anonymised", count=count, decisions=decisions, appeals=appeals)
    return count + decisions
