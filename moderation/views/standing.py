"""What a member reads of their own standing: how far the moderators keep them back, and why."""

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils import timezone

from users.middleware import profile_columns
from users.selectors_restrictions import restriction_in_force

from ..models import AccountDecision
from ..selectors_members import decisions_of, entry_label


def drawn(decision: AccountDecision) -> AccountDecision:
    """Ready ``decision`` to be drawn: what a removal took away, named in words."""
    decision.entry_label = entry_label(decision.entry.get("kind", ""))
    return decision


@login_required
def account_standing(request):
    """List the restriction that holds and the decisions about the member, newest first.

    Opening it is what marks the decisions seen; the ones that were not are drawn
    as new this once.
    """
    columns = profile_columns(request)
    restriction = restriction_in_force(columns[1], columns[2]) if columns else ""
    decisions = [drawn(decision) for decision in decisions_of(request.user)]
    unread = [decision.pk for decision in decisions if decision.seen_at is None]
    if unread and request.method == "GET":
        AccountDecision.objects.filter(pk__in=unread).update(seen_at=timezone.now())
    return render(
        request,
        "moderation/standing.html",
        {
            "restriction": restriction,
            "ends_at": columns[2] if columns else None,
            "decisions": decisions,
            "unread": set(unread),
        },
    )
