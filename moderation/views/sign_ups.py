"""Who asks to join: the requests to answer, those turned down, the blocked e-mail providers."""

from urllib.parse import urlencode

from django.contrib import messages
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST

from moviebuff.mail import can_send
from moviebuff.pagination import page_of, paged_render
from users.models import EmailDomainBlock
from users.selectors_sign_ups import live_sign_ups, registration_mode

from ..access import can, staff_required
from ..forms_sign_ups import AnswerForm, EmailDomainForm
from ..models import Capability
from ..sections import sections_for
from ..selectors_sign_ups import (
    SIGN_UP_STATES,
    awaiting_address_count,
    sign_up_queue,
    with_warnings,
)
from ..services.sign_ups import (
    email_domain_add,
    email_domain_remove,
    sign_ups_accept,
    sign_ups_drop,
    sign_ups_refuse,
)
from .choices import NEWEST, OLDEST, QUEUE_ORDERS, newest_first, one_of

PER_PAGE = 50


@staff_required(Capability.MANAGE_SIGN_UPS)
def moderation_sign_ups(request):
    state = one_of(request, "state", SIGN_UP_STATES, "waiting")
    _sort, newest = newest_first(request, NEWEST if state == "refused" else OLDEST)
    page, next_page_url = page_of(request, sign_up_queue(state, newest_first=newest), PER_PAGE)
    return paged_render(
        request,
        "moderation/sign_ups.html",
        "moderation/partials/sign_up_rows.html",
        {
            "sections": sections_for(request.user, "sign_ups"),
            "rows": with_warnings(list(page.object_list)),
            "next_page_url": next_page_url,
            "state": state,
            "newest_first": newest,
            "default_newest": state == "refused",
            "mode": registration_mode(),
            "awaiting_address": awaiting_address_count(),
            "mails": can_send(),
            "may_change_settings": can(request.user, Capability.MANAGE_SETTINGS),
            "answer_form": AnswerForm(),
        },
    )


@staff_required(Capability.MANAGE_SIGN_UPS)
@require_POST
def moderation_sign_ups_answer(request):
    form = AnswerForm(request.POST)
    back = _back(request.POST.get("state", ""), request.POST.get("sort", ""))
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect(back)
    requests = list(live_sign_ups().filter(pk__in=form.cleaned_data["ids"]).order_by("pk"))
    action = form.cleaned_data["action"]
    if action == AnswerForm.DROP:
        done = sign_ups_drop(by=request.user, requests=requests)
        if done:
            messages.success(
                request,
                ngettext("%(count)d request deleted.", "%(count)d requests deleted.", len(done))
                % {"count": len(done)},
            )
    elif action == AnswerForm.ACCEPT:
        made, taken = sign_ups_accept(by=request.user, requests=requests)
        done = made + taken
        if made:
            messages.success(
                request,
                ngettext("%(count)d account made.", "%(count)d accounts made.", len(made))
                % {"count": len(made)},
            )
        for name in taken:
            messages.warning(
                request,
                _("%(name)s is taken now: that request was left as it is.") % {"name": name},
            )
    else:
        refused = done = sign_ups_refuse(
            by=request.user, requests=requests, reason=form.cleaned_data["reason"]
        )
        if refused:
            messages.success(
                request,
                ngettext(
                    "%(count)d request turned down.",
                    "%(count)d requests turned down.",
                    len(refused),
                )
                % {"count": len(refused)},
            )
    if not done and action == AnswerForm.DROP:
        messages.info(request, _("Those requests were gone already."))
    elif not done:
        messages.info(request, _("Those requests were answered already."))
    return redirect(back)


def _back(state: str, sort: str) -> str:
    """The queue as it was read, and nowhere else."""
    asked = {}
    if state in SIGN_UP_STATES and state != "waiting":
        asked["state"] = state
    if sort in QUEUE_ORDERS:
        asked["sort"] = sort
    queue = reverse("moderation_sign_ups")
    return f"{queue}?{urlencode(asked)}" if asked else queue


@staff_required(Capability.MANAGE_SIGN_UPS)
def moderation_email_domains(request):
    form = EmailDomainForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        domain = form.cleaned_data["domain"]
        if email_domain_add(by=request.user, domain=domain) is None:
            messages.info(request, _("%(domain)s was blocked already.") % {"domain": domain})
        else:
            messages.success(
                request, _("Sign-ups from %(domain)s are refused now.") % {"domain": domain}
            )
        return redirect("moderation_email_domains")
    page, next_page_url = page_of(request, EmailDomainBlock.objects.all(), PER_PAGE)
    response = paged_render(
        request,
        "moderation/email_domains.html",
        "moderation/partials/email_domain_rows.html",
        {
            "sections": sections_for(request.user, "sign_ups"),
            "rows": page.object_list,
            "next_page_url": next_page_url,
            "form": form,
        },
    )
    if form.errors:
        response.status_code = 400
    return response


@staff_required(Capability.MANAGE_SIGN_UPS)
@require_POST
def moderation_email_domain_remove(request):
    domain = request.POST.get("domain", "").replace("\x00", "")[:253]
    if email_domain_remove(by=request.user, domain=domain):
        messages.success(
            request, _("Sign-ups from %(domain)s are taken again.") % {"domain": domain}
        )
    else:
        messages.info(request, _("%(domain)s was not blocked.") % {"domain": domain})
    return redirect("moderation_email_domains")
