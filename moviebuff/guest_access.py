"""The members' views a visitor may use as their guest account (:mod:`users.guests`)."""

from __future__ import annotations

from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.shortcuts import redirect
from django.utils.translation import gettext_lazy as _

from moviebuff.bring_from import render_page, sent_forms
from users.guests import KEEP_FIELD, door_open, new_guest, refusal
from users.selectors_sign_ups import guest_in

# Sent with a visitor's word to keep their history: a member whose session ran out sends none.
VISITOR_FIELD = "visitor"
NO_WORD = _("Tick the box to keep your history.")


def member_or_guest(*, opens=None):
    """``login_required``, opened to a visitor's guest account, which views reach by
    :func:`users.guests.acting`.

    ``opens`` names the service whose page a visitor posts from, or tells it from the request and
    the view's arguments: posting there makes the guest, on a ticked box, within the budgets, or
    draws that page again saying why not. The visitor is never signed in.
    """

    def wrap(view):
        @wraps(view)
        def inner(request, *args, **kwargs):
            if request.user.is_authenticated:
                return view(request, *args, **kwargs)
            guest = guest_in(request) if door_open() else None
            # Without a guest, only a visitor's own form makes one; a member signed out signs in.
            from_a_visitor = request.method == "POST" and request.POST.get(VISITOR_FIELD)
            if guest is None and not (door_open() and (from_a_visitor or request.method == "GET")):
                return redirect_to_login(request.get_full_path())
            request.guest = guest
            service = opens(request, *args, **kwargs) if callable(opens) else opens
            if service and request.method == "POST":
                # Asked on every way in, kept guest or not: the box is always there, ticked.
                said = "" if request.POST.get(KEEP_FIELD) else NO_WORD
                if not said and guest is None:
                    said = refusal(request)
                if said:
                    return render_page(
                        request,
                        service,
                        status=400,
                        keep_error=str(said),
                        **sent_forms(service, request.POST),
                    )
                guest = request.guest = guest or new_guest(request)
            if guest is None:
                # Back from another browser, or a week later: the visitor starts from the door.
                return redirect("guest_recap")
            return view(request, *args, **kwargs)

        return inner

    return wrap
