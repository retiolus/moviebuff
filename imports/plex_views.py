"""The pages a Plex import is started from: sign in, choose, read.

Each calls plex.tv inside the request only to open or end a PIN, and is budgeted.
"""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from connectors.media_server import UnreachableServer
from connectors.plex_connector import SignInLapsed
from imports import plex, selectors, tasks
from moviebuff.refusals import said
from moviebuff.throttle import within_budget

# Calls to plex.tv a member may cause in a minute.
PLEX_BUDGET = "imports:plex"
PLEX_RATELIMIT = 10


def _panel():
    return redirect("bring_from", key="plex")


def _too_often(request) -> bool:
    if within_budget(PLEX_BUDGET, request.user.pk, PLEX_RATELIMIT):
        return False
    messages.error(
        request,
        _("That has been asked for several times already. Give it a minute and try again."),
    )
    return True


def _busy(request) -> bool:
    """Whether an import or a reading is already under way, saying so if it is."""
    blocked = selectors.import_blocked(request.user)
    if blocked:
        messages.error(request, blocked)
    return bool(blocked)


@login_required
@require_POST
def sign_in(request):
    """Open a sign-in at plex.tv and send the member there to approve it."""
    if _busy(request):
        return _panel()
    held = selectors.plex_sign_in(request.user)
    if held is not None and held.is_open and held.listed:
        # Its servers are listed: a second PIN would leave this token to nobody.
        return redirect("import_plex_back")
    # Ending the last one asks plex.tv too.
    if _too_often(request) or (plex.still_held(held) and _too_often(request)):
        return _panel()
    try:
        address = plex.open_sign_in(
            request.user,
            forward_url=request.build_absolute_uri(reverse("import_plex_back")),
            opened=plex.opened_in_browser(request.POST),
        )
    except UnreachableServer as error:
        messages.error(request, said(error))
        return _panel()
    tasks.schedule_end(selectors.plex_sign_in(request.user), last=True)
    # Not a redirect: Chromium applies the CSP's ``form-action 'self'`` to a redirect after a form.
    return render(
        request, "imports/plex_away.html", {"address": address, "heading": _("Import from Plex")}
    )


@login_required
def back(request):
    """Where Plex sends the member back to: their servers to choose from, or a wait."""
    sign_in = selectors.plex_sign_in(request.user)
    if sign_in is None or not sign_in.is_open:
        messages.info(request, _("That sign-in to Plex is over. Sign in again."))
        return _panel()
    if selectors.unfinished_job(request.user) is not None:
        # Nothing will read this PIN: end it before the token Plex minted is left behind.
        tasks.queue_end(sign_in)
        _busy(request)
        return _panel()
    if sign_in.listed:
        servers = sign_in.servers
    elif _too_often(request):
        return _panel()
    else:
        try:
            servers = plex.list_servers(sign_in)
        except SignInLapsed:
            plex.finish(sign_in)
            messages.info(request, _("That sign-in to Plex is over. Sign in again."))
            return _panel()
        except UnreachableServer as error:
            messages.error(request, said(error))
            return _panel()
        if servers is not None:
            tasks.schedule_end(sign_in)
    return render(
        request,
        "imports/plex.html",
        {"sign_in": sign_in, "servers": servers or [], "waiting": servers is None},
    )


@login_required
@require_POST
def read(request):
    """Send the worker off to read what the member chose."""
    sign_in = selectors.plex_sign_in(request.user)
    if sign_in is None or not sign_in.is_open or not sign_in.listed:
        messages.info(request, _("That sign-in to Plex is over. Sign in again."))
        return _panel()
    if _busy(request):
        if not sign_in.is_reading:
            tasks.queue_end(sign_in)
        return _panel()
    chosen = [str(value) for value in request.POST.getlist("server")]
    if not plex.arm(
        sign_in,
        chosen=chosen,
        watchlist=bool(request.POST.get("watchlist")),
        account=bool(request.POST.get("account")),
    ):
        messages.error(request, _("Choose what to read."))
        return redirect("import_plex_back")
    if tasks.queue_pull_plex(sign_in):
        messages.success(request, _("Your Plex is being read. The import will appear here."))
    return _panel()


@login_required
@require_POST
def cancel(request):
    """Forget a sign-in the member gave up on."""
    sign_in = selectors.plex_sign_in(request.user)
    if sign_in is not None and sign_in.opened_at is not None and not sign_in.is_reading:
        tasks.queue_end(sign_in)
    return _panel()
