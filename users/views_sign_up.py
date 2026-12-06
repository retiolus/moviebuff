"""Signing up: the form, the link that confirms an address, and an invitation's way in."""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.functional import SimpleLazyObject
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from moviebuff import mail
from moviebuff.throttle import client_address, within_rolling_budget

from .forms import RegisterForm
from .invitations import forget_via, inviter_in, remember_via, via_in
from .models import CONFIRM_WITHIN, RegistrationMode, SignUpRequest
from .selectors_sign_ups import (
    guest_in,
    link_hash,
    live_sign_ups,
    mailbox,
    registration_mode,
    request_with_link,
    sign_up_settings,
    usable_invite,
)
from .services import (
    InviteSpent,
    NameTaken,
    ask_to_join,
    confirm_address,
    send_the_link_again,
    settle,
)

# Sign-ups one address may send in an hour: a household, far short of a script reserving names.
SIGN_UPS_PER_HOUR = 5
# New links one request may be sent in an hour: enough for a spammed mail, too few to abuse.
LINKS_PER_HOUR = 3
# The request whose link this browser may ask to be sent again. A signed cookie lasting as long
# as a link, not a session that would outlive it by two weeks.
PENDING = "sign_up_pending"
PENDING_SALT = "users.sign_up_pending"
# Links one address may be sent in an hour and a day, however many requests name it: a stranger
# must not make this server write to somebody at will.
LINKS_TO_AN_ADDRESS_PER_HOUR = 3
LINKS_TO_AN_ADDRESS_PER_DAY = 10
# How long an invitation code in an address can be read as one.
INVITE_CODE_MAX = 64


def _invite_from(request):
    code = (request.POST.get("invite") or request.GET.get("invite") or "")[:INVITE_CODE_MAX]
    return code, usable_invite(code)


@sensitive_post_parameters()
def register(request):
    """Make an account, ask a moderator for one, or say that nobody can, per the server's mode.

    An invitation that can still be used makes the account without a moderator, whatever the mode.
    """
    code, invite = _invite_from(request)
    remember_via(request)
    # An invitation code names its own maker, who wins over a link's name.
    via = "" if invite else via_in(request)
    inviter = inviter_in(via)
    mode = registration_mode()
    gate = sign_up_settings()
    context = {
        "invite": invite,
        "invite_spent": bool(code) and invite is None,
        "inviter": inviter,
        "via": via,
        "guest": guest_in(request),
    }
    context["brings_history"] = bool(context["guest"]) and context["guest"].import_jobs.exists()
    if mode == RegistrationMode.CLOSED and invite is None:
        context.update(closed=True, closed_message=gate.closed_message)
        return render(request, "users/register.html", context)
    if inviter is not None:
        from moviebuff.welcome import invitation_posters

        # Read only if a page is drawn: a sign-up that goes through is sent on.
        context["posters"] = SimpleLazyObject(lambda: invitation_posters(inviter))
    approval = mode == RegistrationMode.APPROVAL and invite is None
    form = RegisterForm(
        request.POST or None,
        asks_why=approval and gate.reason_required,
        confirms=mail.can_send(),
    )
    context.update(form=form, approval=approval)
    if request.method == "POST" and form.is_valid():
        if not within_rolling_budget(
            "users:sign-up", client_address(request), SIGN_UPS_PER_HOUR, window=3600
        ):
            messages.error(
                request, _("That is a lot of sign-ups from one place in an hour. Try again later.")
            )
            return render(request, "users/register.html", context, status=429)
        return _ask(request, form, context, approval=approval, invite=invite, inviter=inviter)
    return render(request, "users/register.html", context)


def _ask(request, form, context, *, approval, invite, inviter):
    try:
        with transaction.atomic():
            asked = ask_to_join(
                username=form.cleaned_data["username"],
                email=form.cleaned_data["email"],
                raw_password=form.cleaned_data["password1"],
                note=form.cleaned_data.get("note", ""),
                terms_accepted_at=timezone.now(),
                language=translation.get_language() or "",
                needs_approval=approval,
                invite=invite,
                invited_via=inviter,
                client_ip=client_address(request),
                guest=context["guest"],
                may_send=lambda: may_write_to(form.cleaned_data["email"]),
            )
            member = settle(asked)
    except InviteSpent:
        form.add_error(None, _("This invitation ran out just now. Ask for another one."))
        context.update(invite=None, invite_spent=True)
        return render(request, "users/register.html", context, status=409)
    except (ValidationError, IntegrityError, NameTaken) as err:
        # Asked for by another request between the form's check and this one.
        if isinstance(err, ValidationError) and "username" not in err.message_dict:
            raise
        unique = get_user_model()._meta.get_field("username").error_messages["unique"]
        form.add_error("username", unique)
        return render(request, "users/register.html", context)
    forget_via(request)
    if context["guest"] is not None and asked.guest_id is None:
        messages.warning(
            request, _("Your imported history was erased meanwhile. Import it again once in.")
        )
    if member is not None:
        messages.success(request, _("Your account is ready. Sign in to start."))
        if asked.guest_id is not None:
            # Straight to the year their history was brought for.
            year = f"{reverse('actor', args=[member.username])}?tab=year"
            return redirect(f"{reverse('login')}?{urlencode({'next': year})}")
        return redirect("login")
    if asked.awaits_address:
        if not asked.link_sent:
            messages.warning(
                request,
                _(
                    "Too many links went to this address lately: none was sent now. "
                    "Have it sent again later."
                ),
            )
        return remember_pending(redirect("sign_up_sent"), asked)
    messages.success(
        request, _("Thank you. You can sign in as soon as a moderator accepts your account.")
    )
    return redirect("login")


def invite(request, code):
    """Where an invitation link points: the sign-up form, with the invitation on it."""
    return redirect(f"{reverse('register')}?{urlencode({'invite': code[:INVITE_CODE_MAX]})}")


def may_write_to(address: str) -> bool:
    """Spend one link to ``address`` if its budgets allow; the hashed mailbox is counted."""
    hashed = link_hash(mailbox(address))
    return within_rolling_budget(
        "users:links-to", hashed, LINKS_TO_AN_ADDRESS_PER_HOUR, window=3600
    ) and within_rolling_budget(
        "users:links-to-daily", hashed, LINKS_TO_AN_ADDRESS_PER_DAY, window=24 * 3600
    )


def remember_pending(response, asked: SignUpRequest):
    """Let this browser have the link of ``asked`` sent again, for as long as a link works."""
    response.set_signed_cookie(
        PENDING,
        str(asked.pk),
        salt=PENDING_SALT,
        max_age=int(CONFIRM_WITHIN.total_seconds()),
        httponly=True,
        samesite="Lax",
        secure=settings.SESSION_COOKIE_SECURE,
    )
    return response


def _pending(request) -> SignUpRequest | None:
    pk = request.get_signed_cookie(
        PENDING,
        default="",
        salt=PENDING_SALT,
        max_age=int(CONFIRM_WITHIN.total_seconds()),
    )
    asked = live_sign_ups().filter(pk=int(pk)).first() if pk.isdecimal() else None
    return asked if asked is not None and asked.awaits_address else None


@never_cache
def sign_up_sent(request):
    """Say that a link went to the applicant's address, and offer to send it again."""
    hours = int(CONFIRM_WITHIN.total_seconds() // 3600)
    return render(request, "users/sign_up_sent.html", {"asked": _pending(request), "hours": hours})


@require_POST
def sign_up_send_again(request):
    asked = _pending(request)
    if asked is None:
        messages.error(request, _("There is no link waiting to be sent again. Sign up or sign in."))
        return redirect("login")
    if (
        not within_rolling_budget("users:sign-up-link", asked.pk, LINKS_PER_HOUR, window=3600)
        or not within_rolling_budget(
            "users:sign-up-link-from", client_address(request), LINKS_PER_HOUR * 3, window=3600
        )
        or not may_write_to(asked.email)
    ):
        messages.error(request, _("A link was sent several times already. Try again in an hour."))
    elif send_the_link_again(asked):
        messages.success(
            request, _("A new link is on its way. The ones sent before no longer work.")
        )
    else:
        messages.error(request, _("No link could be sent. Sign up again in a moment."))
    return redirect("sign_up_sent")


@never_cache
def sign_up_confirm(request, token):
    """Confirm an address: a page with a button, so a mail scanner opening the link does not."""
    if request.method != "POST":
        works = request_with_link(token) is not None
        return render(
            request, "users/sign_up_confirm.html", {"works": works}, status=200 if works else 404
        )
    try:
        confirmed = confirm_address(token)
    except NameTaken:
        asked = request_with_link(token)
        if asked is not None:
            asked.delete()
        messages.error(request, _("That name was taken meanwhile. Sign up again with another one."))
        return redirect("register")
    if confirmed is None:
        return render(request, "users/sign_up_confirm.html", {"works": False}, status=404)
    if confirmed.member is not None:
        messages.success(
            request, _("Your address is confirmed and your account is ready. Sign in to start.")
        )
    else:
        messages.success(
            request,
            _(
                "Your address is confirmed. You can sign in as soon as a moderator "
                "accepts your account."
            ),
        )
    return redirect("login")
