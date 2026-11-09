"""What a member reads of their own standing: how far the moderators keep them back, and why."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from users.middleware import profile_columns
from users.models import Restriction
from users.selectors_restrictions import restriction_in_force

from ..forms_appeals import AppealForm
from ..models import APPEAL_TEXT_MAX, AccountDecision
from ..selectors_appeals import (
    APPEALED,
    NOT_APPEALABLE,
    OVERTURNED,
    TOO_LATE,
    appeal_closes_at,
    appeal_refusal,
)
from ..selectors_members import decisions_of, entry_label
from ..services.appeals import AppealRefused, appeal_make


def drawn(decision: AccountDecision) -> AccountDecision:
    """Ready ``decision`` to be drawn: what a removal took away, named in words, and its appeal."""
    decision.entry_label = entry_label(decision.entry.get("kind", ""))
    decision.appeal_row = getattr(decision, "appeal", None)
    decision.can_appeal = decision.appeal_row is None and not appeal_refusal(decision)
    decision.appeal_closes_at = appeal_closes_at(decision)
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
            "leaving_url": _leaving_url() if restriction == Restriction.LEAVING else "",
            "decisions": decisions,
            "unread": set(unread),
            "appeal_max": APPEAL_TEXT_MAX,
        },
    )


def _leaving_url() -> str:
    try:
        return reverse("account_leaving")
    except NoReverseMatch:
        return ""


REFUSALS = {
    "not_yours": gettext_lazy("That decision is not about your account."),
    NOT_APPEALABLE: gettext_lazy("This decision cannot be appealed."),
    OVERTURNED: gettext_lazy("This decision was already overturned."),
    APPEALED: gettext_lazy("You already appealed this decision."),
    TOO_LATE: gettext_lazy("The time to appeal this decision has passed."),
}


@login_required
@require_POST
def account_appeal(request, decision_id):
    """Take the one appeal a member may make against a decision about them."""
    back = f"{reverse('account_standing')}#decision-{decision_id}"
    form = AppealForm(request.POST)
    if not form.is_valid():
        messages.error(
            request,
            _("Say why this decision is a mistake, in at most %(max)d characters.")
            % {"max": APPEAL_TEXT_MAX},
        )
        return redirect(back)
    try:
        appeal_make(user=request.user, decision_id=decision_id, text=form.cleaned_data["text"])
    except AppealRefused as refused:
        messages.error(request, REFUSALS[str(refused)])
    else:
        messages.success(request, _("Your appeal is sent. The moderators answer it on this page."))
    return redirect(back)
