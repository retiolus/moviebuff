"""A member deleting their own account: asked for, hidden at once, erased after the grace.

Until the day it is erased the account is hidden as a suspended one is, and only
its member can call it off, from the one page they reach once signed in.
"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from .forms import PasswordAndCodeForm, PasswordCheckForm
from .middleware import profile_columns
from .models import SUSPENSION_GRACE, Restriction
from .selectors_restrictions import restriction_in_force
from .services_restrictions import KeptBackByModerators, leave, stay
from .two_factor import has_two_factor, obstacle, verify_second_factor, why_refused, within_tries

LEAVE_TEMPLATE = "users/account_leave.html"


def _kept_back_reason(restriction: str) -> str:
    reasons = {
        Restriction.LIMITED: _("Your account is limited by the moderators."),
        Restriction.FROZEN: _("Your account is frozen by the moderators."),
        Restriction.SUSPENDED: _("Your account is suspended by the moderators."),
    }
    return " ".join(
        (
            reasons.get(restriction, ""),
            _(
                "It cannot be deleted from here while that holds. Write to the moderators "
                "if you want it erased."
            ),
        )
    ).strip()


def _leave_page(request, form, *, kept_back: str = "", status: int = 200):
    return render(
        request,
        LEAVE_TEMPLATE,
        {
            "form": form,
            "kept_back": _kept_back_reason(kept_back) if kept_back else "",
            "grace_days": SUSPENSION_GRACE.days,
        },
        status=status,
    )


@sensitive_post_parameters()
@login_required
def account_leave(request):
    """Ask for the password, and a code with two-step sign-in, then hide the account to erase it."""
    columns = profile_columns(request)
    held = restriction_in_force(columns[1], columns[2]) if columns else ""
    two_step = has_two_factor(request.user)
    form_class = PasswordAndCodeForm if two_step else PasswordCheckForm
    form = form_class(request.POST or None, user=request.user)
    if held == Restriction.LEAVING:
        return redirect("account_leaving")
    if held:
        status = 409 if request.method == "POST" else 200
        return _leave_page(request, form, kept_back=held, status=status)
    if request.method != "POST":
        return _leave_page(request, form)
    if not form.is_valid():
        return _leave_page(request, form, status=400)
    if two_step:
        # Spent only once the password is right, as on the two-step pages: a
        # session alone must not use up the tries the owner will need.
        if not within_tries(request.user):
            form.add_error(None, _("Too many tries. Wait a few minutes and try again."))
            return _leave_page(request, form, status=429)
        code = form.cleaned_data["code"]
        in_the_way = obstacle(request.user, code)
        if verify_second_factor(request.user, code) is None:
            form.add_error("code", why_refused(in_the_way))
            return _leave_page(request, form, status=400)
    try:
        leave(request.user)
    except KeptBackByModerators as refused:
        return _leave_page(request, form, kept_back=refused.restriction, status=409)
    messages.success(request, _("Your account is hidden, and will be erased."))
    return redirect("account_leaving")


@login_required
def account_leaving(request):
    """Say when the account is erased, and offer to call it off."""
    columns = profile_columns(request)
    if not columns or columns[1] != Restriction.LEAVING:
        return redirect(reverse("settings") + "?tab=security")
    return render(request, "users/account_leaving.html", {"ends_at": columns[2]})


@login_required
@require_POST
def account_leaving_cancel(request):
    """Call the member's leaving off; nothing the moderators set is lifted by it."""
    if stay(request.user):
        messages.success(
            request,
            _("Your account is back, as it was. Other servers are told it is back too."),
        )
        return redirect("home")
    messages.info(request, _("Your account was not being deleted: nothing changed."))
    return redirect(reverse("settings") + "?tab=security")
