"""The appeals members make against decisions: the queue to answer, and each one."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _

from moviebuff.mail import can_send
from moviebuff.pagination import page_of, paged_render

from ..access import can, staff_required
from ..forms_appeals import AnswerForm
from ..models import Capability
from ..sections import sections_for
from ..selectors_appeals import APPEAL_VIEWS, appeal_queue, appeal_with_decision
from ..services.appeals import AppealRefused, appeal_answer, may_answer
from .choices import NEWEST, OLDEST, newest_first, one_of
from .standing import drawn

PER_PAGE = 50


@staff_required(Capability.MANAGE_APPEALS)
def moderation_appeals(request):
    view = one_of(request, "state", APPEAL_VIEWS, "pending")
    _sort, newest = newest_first(request, NEWEST if view == "answered" else OLDEST)
    page, next_page_url = page_of(request, appeal_queue(view, newest_first=newest), PER_PAGE)
    return paged_render(
        request,
        "moderation/appeals.html",
        "moderation/partials/appeal_rows.html",
        {
            "sections": sections_for(request.user, "appeals"),
            "rows": page.object_list,
            "next_page_url": next_page_url,
            "view": view,
            "newest_first": newest,
            "default_newest": view == "answered",
        },
    )


def _appeal_page(request, appeal, *, form=None):
    decision = drawn(appeal.decision)
    return render(
        request,
        "moderation/appeal.html",
        {
            "appeal": appeal,
            "decision": decision,
            "member": decision.member,
            "form": form or AnswerForm(),
            "may_answer": may_answer(request.user, appeal),
            "may_open_members": can(request.user, Capability.MANAGE_USERS),
            "mails": can_send(),
            "staff": True,
            "unread": set(),
        },
        status=400 if form is not None and form.errors else 200,
    )


@staff_required(Capability.MANAGE_APPEALS)
def moderation_appeal(request, appeal_id):
    """Show an appeal with the decision it is against, and take the answer to it."""
    appeal = appeal_with_decision(appeal_id)
    if appeal is None or appeal.decision.member is None:
        raise Http404
    if request.method != "POST":
        return _appeal_page(request, appeal)
    if not may_answer(request.user, appeal):
        raise PermissionDenied
    form = AnswerForm(request.POST)
    if not form.is_valid():
        return _appeal_page(request, appeal, form=form)
    accept = form.cleaned_data["action"] == AnswerForm.ACCEPT
    try:
        answered = appeal_answer(
            by=request.user, appeal=appeal, accept=accept, answer=form.cleaned_data["answer"]
        )
    except AppealRefused:
        messages.info(request, _("Somebody answered this appeal first."))
    else:
        messages.success(request, _answered(accept, kept=answered.restriction_kept))
    return redirect("moderation_appeals")


def _answered(accept: bool, *, kept: bool) -> str:
    if not accept:
        return _("The appeal is turned down, and the member is told.")
    if kept:
        return _(
            "The appeal is accepted, and the member is told. The restriction on the account "
            "comes from a later decision, and stays."
        )
    return _("The appeal is accepted, and the member is told.")
