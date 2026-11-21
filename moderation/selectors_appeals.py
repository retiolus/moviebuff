"""Reading appeals: which decisions a member may still appeal, and the queue of those to answer."""

from datetime import datetime, timedelta

from django.utils import timezone

from .models import APPEAL_WITHIN_DAYS, AccountDecision, Appeal, AppealState, DecisionKind

# Lifting a restriction is good news, and a member has nothing to contest in it.
APPEALABLE = (
    DecisionKind.WARN,
    DecisionKind.LIMIT,
    DecisionKind.FREEZE,
    DecisionKind.SUSPEND,
    DecisionKind.REMOVE,
    DecisionKind.REVIEW,
)
APPEAL_VIEWS = ("pending", "answered")

NOT_APPEALABLE = "not_appealable"
OVERTURNED = "overturned"
APPEALED = "appealed"
TOO_LATE = "too_late"


def appeal_closes_at(decision: AccountDecision) -> datetime:
    return decision.created_at + timedelta(days=APPEAL_WITHIN_DAYS)


def appeal_refusal(decision: AccountDecision, *, now: datetime | None = None) -> str:
    """Say why ``decision`` cannot be appealed, or ``""`` when it can.

    Reads the appeal through the relation, so a list that selected it asks nothing more.
    """
    if decision.kind not in APPEALABLE:
        return NOT_APPEALABLE
    if decision.overturned_at is not None:
        return OVERTURNED
    if getattr(decision, "appeal", None) is not None:
        return APPEALED
    if (now or timezone.now()) > appeal_closes_at(decision):
        return TOO_LATE
    return ""


# An appeal whose member was erased can be answered by nobody. The erasures this app
# makes delete those still waiting; one made elsewhere (the admin) leaves them behind.
WAITING = {"state": AppealState.PENDING, "decision__member__isnull": False}


def appeal_queue(view: str = "pending", *, newest_first: bool | None = None):
    """The appeals waiting for an answer, oldest first; or those answered, latest first.

    ``newest_first`` turns either around.
    """
    appeals = Appeal.objects.select_related("decision", "decision__member")
    if view == "answered":
        appeals, when = appeals.exclude(state=AppealState.PENDING), "answered_at"
    else:
        appeals, when = appeals.filter(**WAITING), "created_at"
    if newest_first is None:
        newest_first = view == "answered"
    return appeals.order_by(*((f"-{when}", "-pk") if newest_first else (when, "pk")))


def pending_appeal_count() -> int:
    return Appeal.objects.filter(**WAITING).count()


def appeal_with_decision(pk: int) -> Appeal | None:
    return (
        Appeal.objects.select_related("decision", "decision__member", "decision__by")
        .filter(pk=pk)
        .first()
    )
