"""The figures tab: what happened in the last 7, 30 or 90 days, beside the days before."""

from django.shortcuts import render
from django.utils.translation import gettext_lazy as _

from ..access import staff_required
from ..models import Capability, DecisionKind
from ..sections import sections_for
from ..selectors_figures import PERIODS, figures_for, period_of

ROWS = [
    ("new_members", _("New members")),
    ("active_members", _("Members who signed in")),
    ("sign_up_requests", _("Sign-up requests")),
    ("entries", _("Entries logged")),
    ("lists", _("Lists created")),
    ("posts_sent", _("Posts sent")),
    ("posts_received", _("Posts received from other servers")),
    ("reactions_given", _("Reactions given")),
    ("reactions_received", _("Reactions received")),
    ("reports_opened", _("Reports opened")),
    ("reports_closed", _("Reports closed")),
    ("appeals", _("Appeals")),
    ("servers", _("Servers met for the first time")),
    ("remote_accounts", _("Accounts of other servers met for the first time")),
]


@staff_required(Capability.VIEW_DASHBOARD)
def moderation_figures(request):
    days = period_of(request.GET.get("days", ""))
    figures = figures_for(days)
    kinds = dict(DecisionKind.choices)
    return render(
        request,
        "moderation/figures.html",
        {
            "sections": sections_for(request.user, "figures"),
            "days": days,
            "periods": PERIODS,
            "rows": [(label, figures[key]) for key, label in ROWS],
            "decisions": [(kinds[kind], figure) for kind, figure in figures["decisions"]],
        },
    )
