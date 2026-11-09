"""Mentions held back as likely spam: the queue, and what a moderator decides about each note."""

from django.contrib import messages
from django.shortcuts import redirect
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST

from fedi.services.spam import spam_settings
from moviebuff.pagination import page_of, paged_render

from ..access import can, staff_required
from ..forms_spam import HeldDecisionForm
from ..models import Capability
from ..sections import sections_for
from ..selectors_accounts import account_known
from ..selectors_spam import held_groups, held_note_queue
from ..services.spam import RELEASE, SUSPEND, held_decide

PER_PAGE = 30


@staff_required(Capability.MANAGE_REPORTS)
def moderation_held(request):
    page, next_page_url = page_of(request, held_note_queue(), PER_PAGE)
    groups = held_groups([row["key"] for row in page.object_list])
    may_open_accounts = can(request.user, Capability.MANAGE_FEDERATION)
    for group in groups:
        address = group["sender"]["address"]
        group["account_page"] = bool(address and may_open_accounts and account_known(address))
    return paged_render(
        request,
        "moderation/held.html",
        "moderation/partials/held_rows.html",
        {
            "sections": sections_for(request.user, "held"),
            "groups": groups,
            "next_page_url": next_page_url,
            "total": page.paginator.count,
            "kept_days": spam_settings().kept_days,
            "may_suspend": may_open_accounts,
            "may_change_settings": can(request.user, Capability.MANAGE_SETTINGS),
            "form": HeldDecisionForm(),
        },
    )


@staff_required(Capability.MANAGE_REPORTS)
@require_POST
def moderation_held_decide(request):
    form = HeldDecisionForm(request.POST)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect("moderation_held")
    action = form.cleaned_data["action"]
    outcome = held_decide(by=request.user, notes=form.cleaned_data["notes"], action=action)
    if outcome.notes and action == RELEASE:
        messages.success(
            request,
            ngettext("%(count)d note released.", "%(count)d notes released.", outcome.notes)
            % {"count": outcome.notes},
        )
    elif outcome.notes:
        messages.success(
            request,
            ngettext("%(count)d note rejected.", "%(count)d notes rejected.", outcome.notes)
            % {"count": outcome.notes},
        )
    if action == SUSPEND and outcome.suspended:
        messages.success(
            request,
            ngettext(
                "%(count)d account suspended.", "%(count)d accounts suspended.", outcome.suspended
            )
            % {"count": outcome.suspended},
        )
    if not outcome.notes:
        messages.info(request, _("Those notes were decided already."))
    return redirect("moderation_held")
