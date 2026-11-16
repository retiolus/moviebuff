"""Signing in with a second step, and turning that step on and off.

A member with two-step sign-in on is not signed in by their password: the
password only earns the page asking for a code, and it is the code that signs
them in. What the password earned is kept in the session for a few minutes and
for that one account, and goes with the first right code or with the clock.
"""

import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import login as auth_login
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django_otp import login as otp_login
from django_otp.plugins.otp_static.models import StaticDevice

from moviebuff.logs import log_evt
from moviebuff.throttle import within_rolling_budget

from .forms import ConfirmAppForm, LoginForm, PasswordAndCodeForm, SecondStepForm
from .models import SUSPENSION_GRACE
from .tasks import end_other_sessions_again
from .two_factor import (
    BACKUP_CODES_LOW,
    PENDING_KEY,
    TRIES,
    TRIES_WINDOW,
    backup_codes_left,
    confirm_enrolment,
    end_other_sessions,
    has_two_factor,
    new_backup_codes,
    obstacle,
    pending_device,
    provisioning,
    turn_off,
    verify_second_factor,
    why_refused,
    within_tries,
)
from .views_sign_up import remember_pending

PENDING = "two_factor_pending"
# Long enough to find the phone and open the app, short enough that a password
# typed on a shared screen is not a door left open for the next person.
PENDING_SECONDS = 300

SECURITY_TAB = "?tab=security"


class LoginView(auth_views.LoginView):
    """Django's sign-in, which stops at the password for a member with a second step."""

    template_name = "users/login.html"
    authentication_form = LoginForm

    def form_invalid(self, form):
        asked = form.sign_up
        waiting_for_address = asked is not None and asked.awaits_address
        response = self.render_to_response(
            self.get_context_data(form=form, send_link_again=waiting_for_address)
        )
        # The password was given, so this browser may have the link sent again.
        return remember_pending(response, asked) if waiting_for_address else response

    def form_valid(self, form):
        user = form.get_user()
        if not has_two_factor(user):
            return super().form_valid(form)
        self.request.session[PENDING] = {
            "user": user.pk,
            # What the password was when it was given: a change of it since then
            # voids the sign-in, as it voids every signed-in session.
            "auth_hash": user.get_session_auth_hash(),
            "backend": user.backend,
            "next": self.get_success_url(),
            "since": int(time.time()),
        }
        return redirect("login_verify")


def _pending_user(request):
    """Return the account whose password was just given, and whether one had been.

    The second answer tells a sign-in that ran out of time from a visit that
    never began one.
    """
    pending = request.session.get(PENDING)
    if not pending:
        return None, None, False
    if time.time() - pending.get("since", 0) > PENDING_SECONDS:
        request.session.pop(PENDING, None)
        return None, None, True
    user = get_user_model().objects.filter(pk=pending["user"], is_active=True).first()
    if user is not None and not constant_time_compare(
        pending.get("auth_hash", ""), user.get_session_auth_hash()
    ):
        user = None
    if user is None:
        # Said no more than a wrong password would say, as Django's own sign-in does.
        request.session.pop(PENDING, None)
    return user, pending, False


@sensitive_post_parameters()
@never_cache
def login_verify(request):
    user, pending, timed_out = _pending_user(request)
    if user is None:
        if request.user.is_authenticated:
            return redirect(settings.LOGIN_REDIRECT_URL)
        if timed_out:
            messages.info(request, _("Sign in again: the code was not given in time."))
        return redirect("login")
    form = SecondStepForm(request.POST or None)
    status = 200
    if request.method == "POST":
        if not within_rolling_budget(
            "users:two-factor-sign-in", request.session.session_key, TRIES, window=TRIES_WINDOW
        ):
            form.add_error(
                None, _("Too many codes were tried. Wait a few minutes, then sign in again.")
            )
            status = 429
        elif form.is_valid():
            code = form.cleaned_data["code"]
            in_the_way = obstacle(user, code)
            device = verify_second_factor(user, code)
            if device is not None:
                del request.session[PENDING]
                auth_login(request, user, backend=pending["backend"])
                otp_login(request, device)
                if isinstance(device, StaticDevice):
                    _say_codes_left(request, user)
                return redirect(pending["next"])
            form.add_error("code", why_refused(in_the_way))
            status = 400
        else:
            status = 400
    return render(request, "users/login_verify.html", {"form": form}, status=status)


def _say_codes_left(request, user) -> None:
    left = backup_codes_left(user)
    said = ngettext(
        "You signed in with a backup code; %(count)d is left.",
        "You signed in with a backup code; %(count)d are left.",
        left,
    ) % {"count": left}
    if left < BACKUP_CODES_LOW:
        advice = _("Make new ones now, in Settings › Security.")
    else:
        advice = _("Make new ones in Settings › Security when they run low.")
    messages.warning(request, f"{said} {advice}")


@sensitive_post_parameters()
@never_cache
@login_required
def two_factor_enrol(request):
    """Show the secret to put in an app, and turn the second step on with its first code.

    Every other session of the account ends with it: one opened with a password
    somebody else learned is exactly what the member is shutting out.
    """
    if has_two_factor(request.user):
        return redirect(reverse("settings") + SECURITY_TAB)
    device = pending_device(request.session, request.user)
    form = ConfirmAppForm(request.POST or None, user=request.user)
    status = 200
    if request.method == "POST":
        status = 400
        if form.is_valid() and not within_tries(request.user):
            form.add_error(None, _("Too many codes were tried. Wait a few minutes and try again."))
            status = 429
        elif form.is_valid():
            codes = confirm_enrolment(request.user, device, form.cleaned_data["code"])
            if codes is not None:
                del request.session[PENDING_KEY]
                otp_login(request, device)
                _sign_out_elsewhere(request)
                messages.success(
                    request, _("Two-step sign-in is on. You were signed out everywhere else.")
                )
                return render(request, "users/two_factor_codes.html", {"codes": codes})
            form.add_error(
                "code",
                _("That code is not right. Check the time on your phone, then try the next one."),
            )
    context = {"form": form, **provisioning(device)}
    return render(request, "users/two_factor_enrol.html", context, status=status)


def _sign_out_elsewhere(request) -> None:
    """End the member's other sessions now, and once more in a minute.

    The second sweep is for a sign-in that was under way during the first,
    whose session is saved only as its request ends.
    """
    keep = request.session.session_key
    end_other_sessions(request.user, keep=keep)
    try:
        end_other_sessions_again.apply_async(args=[request.user.pk, keep], countdown=60)
    except Exception as exc:  # broker outage: the first sweep stands on its own
        log_evt("two_factor.sweep_not_queued", user_id=request.user.pk, error=str(exc))


def _password_and_code(request, template: str, on_success):
    """Answer a page that asks for the password and a code before ``on_success`` runs."""
    if not has_two_factor(request.user):
        return redirect(reverse("settings") + SECURITY_TAB)
    form = PasswordAndCodeForm(request.POST or None, user=request.user)
    if request.method != "POST":
        return render(request, template, {"form": form})
    if not form.is_valid():
        return render(request, template, {"form": form}, status=400)
    # Spent only once the password is right: a session alone must not be able to
    # use up the tries the owner will need.
    if not within_tries(request.user):
        form.add_error(None, _("Too many tries. Wait a few minutes and try again."))
        return render(request, template, {"form": form}, status=429)
    code = form.cleaned_data["code"]
    in_the_way = obstacle(request.user, code)
    if verify_second_factor(request.user, code) is not None:
        return on_success()
    form.add_error("code", why_refused(in_the_way))
    return render(request, template, {"form": form}, status=400)


@sensitive_post_parameters()
@never_cache
@login_required
def two_factor_codes(request):
    """Make a new set of backup codes, with the password and a code from the second step."""

    def renewed():
        codes = new_backup_codes(request.user)
        messages.success(request, _("New backup codes made; the old ones no longer work."))
        return render(request, "users/two_factor_codes.html", {"codes": codes})

    return _password_and_code(request, "users/two_factor_renew.html", renewed)


@sensitive_post_parameters()
@login_required
def two_factor_off(request):
    """Turn the second step off, with the password and a code from it."""

    def turned_off():
        turn_off(request.user)
        messages.success(request, _("Two-step sign-in is off."))
        return redirect(reverse("settings") + SECURITY_TAB)

    return _password_and_code(request, "users/two_factor_off.html", turned_off)


def security_panel(user) -> dict:
    """What the Security panel of Settings shows."""
    on = has_two_factor(user)
    left = backup_codes_left(user) if on else 0
    return {
        "two_factor_on": on,
        "backup_codes_left": left,
        "backup_codes_low": left < BACKUP_CODES_LOW,
        "grace_days": SUSPENSION_GRACE.days,
    }
