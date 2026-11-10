"""Invitations: links that make an account without a moderator, whatever the server's mode."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from fedi.utils import absolute_url
from moviebuff.pagination import page_of, paged_render

from ..access import can, staff_required
from ..forms_sign_ups import InviteForm
from ..models import Capability
from ..sections import sections_for
from ..selectors_sign_ups import invites_for
from ..services.sign_ups import invite_make, invite_withdraw, may_withdraw

PER_PAGE = 50


@staff_required(Capability.INVITE_USERS, Capability.MANAGE_SIGN_UPS)
def moderation_invites(request):
    """The invitations the reader may see, and the form that makes one if they may invite."""
    may_invite = can(request.user, Capability.INVITE_USERS)
    form = InviteForm(request.POST or None)
    if request.method == "POST":
        if not may_invite:
            raise PermissionDenied
        if form.is_valid():
            invite = invite_make(by=request.user, **form.cleaned_data)
            messages.success(request, _("Invitation made. Copy its link and hand it out."))
            return redirect(f"{reverse('moderation_invites')}#invite-{invite.pk}")
    page, next_page_url = page_of(request, invites_for(request.user), PER_PAGE)
    rows = list(page.object_list)
    for invite in rows:
        invite.link = absolute_url(reverse("invite", args=[invite.code]))
        invite.may_withdraw = may_withdraw(request.user, invite)
    response = paged_render(
        request,
        "moderation/invites.html",
        "moderation/partials/invite_rows.html",
        {
            "sections": sections_for(request.user, "invites"),
            "rows": rows,
            "next_page_url": next_page_url,
            "form": form if may_invite else None,
        },
    )
    if form.errors:
        response.status_code = 400
    return response


@staff_required(Capability.INVITE_USERS, Capability.MANAGE_SIGN_UPS)
@require_POST
def moderation_invite_withdraw(request, invite_id):
    invite = get_object_or_404(invites_for(request.user), pk=invite_id)
    if invite_withdraw(by=request.user, invite=invite):
        messages.success(request, _("Invitation withdrawn: its link makes no more accounts."))
    else:
        messages.info(request, _("That invitation was withdrawn already."))
    return redirect("moderation_invites")
