"""Writing the moderation log, and letting go of what it no longer needs to keep."""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from moviebuff.logs import log_evt

from ..models import AccountDecision, Appeal, ModerationAction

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
    """Strip who and to whom from the lines, and from the decisions about members, past retention.

    A decision keeps what it was, when, and the report it came from; the member,
    the moderator, the reason, the rules cited and the entry taken down go, and
    with them what its appeal said and what the moderators answered.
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
