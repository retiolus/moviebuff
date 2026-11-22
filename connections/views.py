"""The buttons a member wires their own media server up with, and the address it calls.

The hook has no session and no CSRF: its secret is its whole authentication.
"""

from __future__ import annotations

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from connections import ingest, known_services, refusals, selectors, services, tasks
from connections.forms import BrowseAddressForm, SwitchesForm, pair_form_for, pull_form_for
from connections.models import MediaServerConnection
from connections.rows import form_ids
from connectors.media_server import UnreachableServer
from imports.selectors import unfinished_job
from moviebuff.bring_from import render_page
from moviebuff.throttle import client_address, within_budget

# Codes spent per client address per minute: bounds guessing; a legitimate server spends one, once.
BIND_BUDGET = "connections:bind"
BIND_RATELIMIT = 10

# Events per connection per minute: clears a season-played burst, bounds a hook left on every tick.
# Counted per connection: addresses are shared or a proxy's.
HOOK_RATELIMIT = 120
HOOK_BUDGET = "connections:hook"

# Backfills per member per minute: each dials a member-chosen address up to fifty times in a worker.
PULL_RATELIMIT = 4
PULL_BUDGET = "connections:pull"


def _back(connection):
    """Come back to the page of the service that was pressed."""
    return redirect("bring_from", key=connection.service)


def _import_waiting(request, connection) -> bool:
    """Say so and answer ``True`` when an import is already waiting on the member.

    Checked before a form is judged: the page draws the waiting import instead of any way in.
    """
    if unfinished_job(request.user) is None:
        return False
    messages.error(
        request, _("Finish or discard the import you already have before starting another.")
    )
    return True


def _own(request, pk) -> MediaServerConnection:
    """Return the member's own connection, or 404. An id is not an access control."""
    return get_object_or_404(MediaServerConnection, pk=pk, user=request.user)


@login_required
@require_POST
def connection_start(request, service):
    """Make the member a connection of one kind, then take the gesture that asked for it.

    The kind is checked against the register first; unknown is a 404.
    """
    if service not in known_services.KNOWN:
        raise Http404
    connection = services.connect(request.user, service=service)
    gesture = {"bind": _bind, "pair": _pair, "pull": _pull}.get(request.POST.get("then", ""))
    return gesture(request, connection) if gesture else _back(connection)


@login_required
@require_POST
def connection_save(request, pk):
    """Keep what the member lets their server write here."""
    connection = _own(request, pk)
    form = SwitchesForm(known_services.service_named(connection.service), request.POST)
    # The form is the list of fields this kind of server has: another kind's column is unreachable.
    form.is_valid()
    switches = list(form.fields)
    for field in switches:
        setattr(connection, field, bool(form.cleaned_data.get(field)))
    connection.save(update_fields=[*switches, "updated_at"])
    messages.success(request, _("Settings saved."))
    return _back(connection)


@login_required
@require_POST
def connection_browse(request, pk):
    """Keep where the member reads their own server, or forget it.

    A complaint is drawn beside the field so a wrong address is not lost to a redirect.
    """
    connection = _own(request, pk)
    form = BrowseAddressForm(request.POST, auto_id=form_ids(connection.service, "browse_"))
    if not form.is_valid():
        return render_page(request, connection.service, browse_form=form)
    connection.browse_url = form.cleaned_data["browse_url"]
    connection.save(update_fields=["browse_url", "updated_at"])
    messages.success(
        request,
        _("Saved.")
        if connection.browse_url
        else _("Forgotten. Your pages no longer offer to open anything on your server."),
    )
    return _back(connection)


@login_required
@require_POST
def connection_regenerate(request, pk):
    """Replace the secret, which is the only way an address that got out is taken back.

    The member's server goes quiet until told the new address.
    """
    connection = _own(request, pk)
    services.regenerate(connection)
    messages.success(
        request,
        _("The address changed. Give the new one to your media server, or it stops being heard."),
    )
    return _back(connection)


@login_required
@require_POST
def connection_delete(request, pk):
    """Forget the connection. What it already wrote is the member's and stays."""
    connection = _own(request, pk)
    connection.delete()
    messages.success(
        request,
        _("Your media server is disconnected. Nothing it already wrote here was removed."),
    )
    # To the tab, not the server's page: a kind removed from the register has a page only while a
    # connection holds it.
    return redirect(f"{reverse('settings')}?tab=connections")


@sensitive_post_parameters("token")
@login_required
@require_POST
def connection_pull(request, pk):
    """Ask the member's server for their library once, and hand the fetch to a worker.

    A fetch already running is refused (a second key would race); the state expires.
    """
    return _pull(request, _own(request, pk))


def _pull(request, connection):
    service = known_services.service_named(connection.service)
    form = pull_form_for(service, request.POST, auto_id=form_ids(connection.service))
    if form is None:
        # Nothing on the panel offers this kind: a request that got here was made by hand.
        raise Http404
    if not within_budget(PULL_BUDGET, request.user.pk, PULL_RATELIMIT):
        messages.error(
            request,
            _("That has been asked for several times already. Give it a minute and try again."),
        )
        return _back(connection)
    if connection.is_pulling:
        messages.error(
            request,
            _(
                "Your library is already being fetched. If nothing has arrived in a quarter of "
                "an hour, this page will offer to ask again."
            ),
        )
        return _back(connection)
    if _import_waiting(request, connection):
        return _back(connection)
    if not form.is_valid():
        # Rendered, not redirected: the complaint belongs beside its field, and no browser refills a
        # key.
        return render_page(request, connection.service, pull_form=form)
    services.arm_backfill(
        connection,
        base_url=form.cleaned_data["base_url"],
        token=form.cleaned_data["token"],
        remote_user_id=form.cleaned_data["remote_user_id"],
    )
    if not tasks.queue_pull(connection):
        # Disarmed by the queueing itself, so the panel offers the button again.
        messages.error(
            request,
            _("This server could not start that just now. Nothing was kept — try again shortly."),
        )
        return _back(connection)
    messages.success(
        request,
        _("Your library is being fetched. You look at it here before anything is added."),
    )
    return _back(connection)


@login_required
@require_POST
def connection_bind(request, pk):
    """Mint the code a member types into their own media server, and show it.

    Needs nothing reachable from here: the one road that works behind a home router.
    """
    return _bind(request, _own(request, pk))


def _bind(request, connection):
    if not within_budget(PULL_BUDGET, request.user.pk, PULL_RATELIMIT):
        messages.error(
            request,
            _("That has been asked for several times already. Give it a minute and try again."),
        )
        return _back(connection)
    if not services.open_binding(connection):
        messages.error(request, _("A code could not be made just now, so try again in a moment."))
        return _back(connection)
    messages.success(
        request, _("Type this code into your media server, under Settings and then MovieBuff.")
    )
    return _back(connection)


@login_required
@require_POST
def connection_drop_code(request, pk):
    """Forget a code the member has decided not to use."""
    connection = _own(request, pk)
    services.drop_binding(connection)
    return _back(connection)


@csrf_exempt
@require_POST
def plugin_claim(request):
    """Trade a code for the address a member's media server should post to.

    The code is the whole authentication: a refusal never says lapsed or unknown.
    """
    ip = client_address(request)
    if not within_budget(BIND_BUDGET, ip, BIND_RATELIMIT):
        return JsonResponse({"reason": "Too many attempts. Try again in a minute."}, status=429)
    if len(request.body) > ingest.MAX_BODY_BYTES:
        return HttpResponse(status=413)
    try:
        asked = json.loads(request.body or b"{}")
    except ValueError:
        asked = None
    if not isinstance(asked, dict):
        return JsonResponse({"reason": "That was not a claim."}, status=400)

    connection = services.spend_binding(
        asked.get("code"),
        remote_user_id=asked.get("user_id", ""),
        remote_user_name=asked.get("user_name", ""),
        # Where the browser was when it pressed Connect; judged before it is kept: the caller proved
        # only a code.
        browse_url=asked.get("browse_url", ""),
    )
    if connection is None:
        # One answer for unknown, lapsed and spent codes, so this is no oracle for guessing.
        return JsonResponse({"reason": "That code is not one this server is holding."}, status=404)

    return JsonResponse(
        {
            "hook_url": request.build_absolute_uri(
                reverse("connection_hook", args=[connection.secret])
            ),
            "account": connection.user.get_username(),
        }
    )


@login_required
@require_POST
def connection_pair(request, pk):
    """Ask the member's server for a code they can approve from inside it.

    Called here with the shortest read: a code is worth showing only while the page is open.
    """
    return _pair(request, _own(request, pk))


def _pair(request, connection):
    service = known_services.service_named(connection.service)
    form = pair_form_for(service, request.POST, auto_id=form_ids(connection.service, "pair_"))
    if form is None:
        raise Http404
    if not within_budget(PULL_BUDGET, request.user.pk, PULL_RATELIMIT):
        messages.error(
            request,
            _("That has been asked for several times already. Give it a minute and try again."),
        )
        return _back(connection)
    if connection.is_pulling:
        messages.error(request, _("Your library is already being fetched."))
        return _back(connection)
    if _import_waiting(request, connection):
        return _back(connection)
    if not form.is_valid():
        return render_page(request, connection.service, pair_form=form)
    try:
        services.open_pairing(connection, base_url=form.cleaned_data["base_url"])
    except UnreachableServer as refusal:
        messages.error(request, refusals.said(refusal))
        return _back(connection)
    messages.success(request, _("Your server gave a code. Approve it there, then come back here."))
    return _back(connection)


@login_required
@require_POST
def connection_claim(request, pk):
    """Check whether the member has approved the code, and start the fetch if so.

    Asked of their server: not yet, expired and approved need different remedies.
    """
    connection = _own(request, pk)
    if not within_budget(PULL_BUDGET, request.user.pk, PULL_RATELIMIT):
        messages.error(
            request,
            _("That has been asked for several times already. Give it a minute and try again."),
        )
        return _back(connection)
    if connection.is_pulling:
        messages.error(request, _("Your library is already being fetched."))
        return _back(connection)
    if unfinished_job(request.user) is not None:
        messages.error(
            request,
            _("Finish or discard the import you already have before starting another."),
        )
        return _back(connection)
    try:
        standing = services.pairing_state(connection)
    except UnreachableServer as refusal:
        messages.error(request, refusals.said(refusal))
        return _back(connection)

    if standing == services.PAIRING_LAPSED:
        services.cancel_pairing(connection)
        messages.error(request, _("That code has run out. Ask for another one."))
        return _back(connection)
    if standing == services.PAIRING_WAITING:
        messages.error(
            request,
            _(
                "Your server has not been told yet. Type the code into it under Settings, "
                "then Quick Connect, and press this again."
            ),
        )
        return _back(connection)

    services.arm_fetch(connection)
    if not tasks.queue_pull(connection):
        messages.error(
            request,
            _("This server could not start that just now. Nothing was kept — try again shortly."),
        )
        return _back(connection)
    messages.success(
        request,
        _("Your library is being fetched. You look at it here before anything is added."),
    )
    return _back(connection)


@login_required
@require_POST
def connection_unpair(request, pk):
    """Forget a code, so a member who mistyped an address need not wait it out."""
    connection = _own(request, pk)
    services.cancel_pairing(connection)
    messages.success(request, _("That code was dropped. You can ask for another one."))
    return _back(connection)


@csrf_exempt
@require_POST
def connection_hook(request, secret):
    """Take one event from a member's media server and answer it straight away.

    The member comes from the URL secret, never the payload; unknown and deleted are the same 404.
    """
    declared = request.META.get("CONTENT_LENGTH") or ""
    if declared.isdigit() and int(declared) > ingest.MAX_BODY_BYTES:
        return HttpResponse(status=413)
    body = request.body
    if len(body) > ingest.MAX_BODY_BYTES:
        return HttpResponse(status=413)

    connection = selectors.by_secret(secret)
    if connection is None:
        raise Http404
    if not within_budget(HOOK_BUDGET, connection.pk, HOOK_RATELIMIT):
        return HttpResponse(status=429)

    # Headers go whole: the allowlist lives in :func:`connections.ingest.receive`.
    ingest.receive(connection, body, dict(request.headers))
    # No page: a media server wants a status code and discards a rendered answer.
    return HttpResponse(status=202)
