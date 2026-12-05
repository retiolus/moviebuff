"""The buttons a member wires their own media server up with, and the address it calls.

The hook has no session and no CSRF: its secret is its whole authentication.
"""

from __future__ import annotations

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import RequestDataTooBig, TooManyFilesSent
from django.http import Http404, HttpResponse, JsonResponse, UnreadablePostError
from django.http.multipartparser import MultiPartParserError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from connections import ingest, known_services, plex, selectors, services, tasks
from connections.forms import BrowseAddressForm, SwitchesForm, pair_form_for, pull_form_for
from connections.known_services import JELLYFIN, PLEX
from connections.models import MediaServerConnection
from connections.rows import form_ids
from connectors import plex_webhook
from connectors.media_server import UnreachableServer
from imports.plex import opened_in_browser
from imports.selectors import import_blocked
from moviebuff import refusals
from moviebuff.bring_from import page_url, render_page
from moviebuff.guest_access import member_or_guest
from moviebuff.throttle import client_address, within_budget
from users.guests import acting, is_guest

# Codes spent per client address per minute: bounds guessing; a legitimate server spends one, once.
BIND_BUDGET = "connections:bind"
BIND_RATELIMIT = 10

# Events per connection per minute: clears a season-played burst, bounds a hook left on every tick.
# Counted per connection: addresses are shared or a proxy's.
HOOK_RATELIMIT = 120
HOOK_BUDGET = "connections:hook"
# Everything a Plex server posts, kept or not: every play, pause and library addition.
PLEX_NOISE_RATELIMIT = 10 * HOOK_RATELIMIT
PLEX_NOISE_BUDGET = "connections:hook:plex"

# Backfills per member per minute: each dials a member-chosen address up to fifty times in a worker.
PULL_RATELIMIT = 4
PULL_BUDGET = "connections:pull"

# Calls to plex.tv a member may cause in a minute.
PLEX_RATELIMIT = 10
PLEX_BUDGET = "connections:plex"

# What a guest's account may do with a connection: read a library once, never link it.
GUEST_GESTURES = ("pair", "pull")


def _guest_may(request, service) -> bool:
    return service == JELLYFIN and request.POST.get("then") in GUEST_GESTURES


# Plex attaches the poster of what was played: dropped unread, but it must be let through.
PLEX_MAX_BODY_BYTES = 4 * 1024 * 1024


def _back(connection):
    """Come back to the page of the service that was pressed."""
    return redirect(page_url(connection.user, connection.service))


def _import_waiting(request, connection) -> bool:
    """Say so and answer ``True`` when an import is already waiting on the member.

    Checked before a form is judged: the page draws the waiting import instead of any way in.
    """
    blocked = import_blocked(acting(request))
    if blocked:
        messages.error(request, blocked)
    return bool(blocked)


def _own(request, pk) -> MediaServerConnection:
    """Return the member's own connection, or 404. An id is not an access control."""
    return get_object_or_404(MediaServerConnection, pk=pk, user=acting(request))


def _own_jellyfin(request, pk) -> MediaServerConnection:
    """Return the member's own Jellyfin connection, or 404.

    Plex keeps its sign-in in the same columns, which Jellyfin's roads would misread.
    """
    connection = _own(request, pk)
    if connection.service != JELLYFIN:
        raise Http404
    return connection


@member_or_guest(opens=lambda request, service: _guest_may(request, service) and service)
@require_POST
def connection_start(request, service):
    """Make the member a connection of one kind, then take the gesture that asked for it.

    The kind is checked against the register first; unknown is a 404. A guest only reads a library.
    """
    if service not in known_services.KNOWN:
        raise Http404
    if is_guest(acting(request)) and not _guest_may(request, service):
        raise Http404
    connection = services.connect(acting(request), service=service)
    # Each kind's own gestures only: a Plex PIN sits in the columns of a Jellyfin code.
    gestures = {
        JELLYFIN: {"bind": _bind, "pair": _pair, "pull": _pull},
        PLEX: {"plex": _plex_sign_in},
    }
    gesture = gestures.get(service, {}).get(request.POST.get("then", ""))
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
    connection = _own_jellyfin(request, pk)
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
    if connection.service == PLEX:
        plex.let_go(connection)
    connection.delete()
    messages.success(
        request,
        _("Your media server is disconnected. Nothing it already wrote here was removed."),
    )
    # To the tab, not the server's page: a kind removed from the register has a page only while a
    # connection holds it.
    return redirect(f"{reverse('settings')}?tab=connections")


@sensitive_post_parameters("token")
@member_or_guest()
@require_POST
def connection_pull(request, pk):
    """Ask the member's server for their library once, and hand the fetch to a worker.

    A fetch already running is refused (a second key would race); the state expires.
    """
    return _pull(request, _own_jellyfin(request, pk))


def _pull(request, connection):
    service = known_services.service_named(connection.service)
    form = pull_form_for(service, request.POST, auto_id=form_ids(connection.service))
    if form is None:
        # Nothing on the panel offers this kind: a request that got here was made by hand.
        raise Http404
    if not within_budget(PULL_BUDGET, acting(request).pk, PULL_RATELIMIT):
        messages.error(
            request,
            _("That has been asked for several times already. Give it a minute and try again."),
        )
        return _back(connection)
    if connection.is_pulling:
        messages.error(
            request,
            _("Your library is already on its way."),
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
            _("MovieBuff could not start that just now. Nothing was kept — try again shortly."),
        )
        return _back(connection)
    messages.success(request, _("Your library is on its way."))
    return _back(connection)


@login_required
@require_POST
def connection_bind(request, pk):
    """Mint the code a member types into their own media server, and show it.

    Needs nothing reachable from here: the one road that works behind a home router.
    """
    return _bind(request, _own_jellyfin(request, pk))


def _bind(request, connection):
    if not within_budget(PULL_BUDGET, acting(request).pk, PULL_RATELIMIT):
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
    connection = _own_jellyfin(request, pk)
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


@member_or_guest()
@require_POST
def connection_pair(request, pk):
    """Ask the member's server for a code they can approve from inside it.

    Called here with the shortest read: a code is worth showing only while the page is open.
    """
    return _pair(request, _own_jellyfin(request, pk))


def _pair(request, connection):
    service = known_services.service_named(connection.service)
    form = pair_form_for(service, request.POST, auto_id=form_ids(connection.service, "pair_"))
    if form is None:
        raise Http404
    if not within_budget(PULL_BUDGET, acting(request).pk, PULL_RATELIMIT):
        messages.error(
            request,
            _("That has been asked for several times already. Give it a minute and try again."),
        )
        return _back(connection)
    if connection.is_pulling:
        messages.error(request, _("Your library is already on its way."))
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


@member_or_guest()
@require_POST
def connection_claim(request, pk):
    """Check whether the member has approved the code, and start the fetch if so.

    Asked of their server: not yet, expired and approved need different remedies.
    """
    connection = _own_jellyfin(request, pk)
    if not within_budget(PULL_BUDGET, acting(request).pk, PULL_RATELIMIT):
        messages.error(
            request,
            _("That has been asked for several times already. Give it a minute and try again."),
        )
        return _back(connection)
    if connection.is_pulling:
        messages.error(request, _("Your library is already on its way."))
        return _back(connection)
    if blocked := import_blocked(acting(request)):
        messages.error(request, blocked)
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
            _("MovieBuff could not start that just now. Nothing was kept — try again shortly."),
        )
        return _back(connection)
    messages.success(request, _("Your library is on its way."))
    return _back(connection)


@member_or_guest()
@require_POST
def connection_unpair(request, pk):
    """Forget a code, so a member who mistyped an address need not wait it out."""
    connection = _own_jellyfin(request, pk)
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
    if declared.isdigit() and int(declared) > PLEX_MAX_BODY_BYTES:
        return HttpResponse(status=413)

    connection = selectors.by_secret(secret)
    if connection is None:
        raise Http404
    if connection.service == PLEX:
        if not within_budget(PLEX_NOISE_BUDGET, connection.pk, PLEX_NOISE_RATELIMIT):
            return HttpResponse(status=429)
        return _plex_hook(request, connection, declared)
    if not within_budget(HOOK_BUDGET, connection.pk, HOOK_RATELIMIT):
        return HttpResponse(status=429)

    if declared.isdigit() and int(declared) > ingest.MAX_BODY_BYTES:
        return HttpResponse(status=413)
    body = request.body
    if len(body) > ingest.MAX_BODY_BYTES:
        return HttpResponse(status=413)

    # Headers go whole: the allowlist lives in :func:`connections.ingest.receive`.
    ingest.receive(connection, body, dict(request.headers))
    # No page: a media server wants a status code and discards a rendered answer.
    return HttpResponse(status=202)


def _plex_hook(request, connection, declared):
    """Keep what Plex says the account holder finished or rated, as Jellyfin's plugin says it.

    Anything else is answered and forgotten.
    """
    if not declared.isdigit():
        # A length is what lets the cap above hold before anything is read.
        return HttpResponse(status=411)
    try:
        payload = plex_webhook.payload_of(request.POST.get("payload"))
    except (RequestDataTooBig, TooManyFilesSent, MultiPartParserError, UnreadablePostError):
        return HttpResponse(status=400)
    if payload is None:
        return HttpResponse(status=400)
    if not plex_webhook.worth_keeping(payload):
        return HttpResponse(status=204)
    if not within_budget(HOOK_BUDGET, connection.pk, HOOK_RATELIMIT):
        return HttpResponse(status=429)
    holder = plex_webhook.holder_name(payload)
    document = plex_webhook.document(
        payload,
        holder_id=connection.remote_user_id or holder,
        holder_name=connection.remote_user_name or holder,
    )
    ingest.receive(connection, json.dumps(document).encode(), dict(request.headers))
    return HttpResponse(status=202)


def _plex_connection(request, pk) -> MediaServerConnection:
    connection = _own(request, pk)
    if connection.service != PLEX:
        raise Http404
    return connection


@login_required
@require_POST
def plex_sign_in(request, pk):
    """Open a sign-in at plex.tv, to put this connection's webhook on the account or take it off.

    Its last look is booked at once: a member who approves and closes the page is linked anyway.
    """
    return _plex_sign_in(request, _plex_connection(request, pk))


def _plex_sign_in(request, connection):
    if connection.is_pulling:
        messages.info(request, _("Plex is already being dealt with. Give it a moment."))
        return _back(connection)
    if not within_budget(PLEX_BUDGET, acting(request).pk, PLEX_RATELIMIT):
        messages.error(
            request,
            _("That has been asked for several times already. Give it a minute and try again."),
        )
        return _back(connection)
    try:
        address, fresh = plex.open_sign_in(
            connection,
            back=request.build_absolute_uri(reverse("plex_back", args=[connection.pk])),
            leaving=bool(request.POST.get("leaving")),
            opened=opened_in_browser(request.POST),
        )
    except UnreachableServer as error:
        messages.error(request, refusals.said(error))
        return _back(connection)
    if fresh and not tasks.queue_link(connection, patient=False):
        # Without its last look, a PIN approved and left behind would mint a token nothing ends.
        plex.finish(connection)
        messages.error(
            request,
            _("MovieBuff could not start that just now. Nothing was kept — try again shortly."),
        )
        return _back(connection)
    # A page that moves on by itself, for the reason the import's does.
    return render(
        request, "imports/plex_away.html", {"address": address, "heading": _("Connect Plex")}
    )


@login_required
def plex_back(request, pk):
    """Where Plex sends the member back to: a worker goes and reads what they approved."""
    connection = _plex_connection(request, pk)
    if plex.came_back_from_plex(connection, request.GET.get("n", "")) and plex.arm(connection):
        connection.refresh_from_db()
        if tasks.queue_link(connection):
            messages.success(
                request,
                _("Plex is being told to stop.")
                if connection.leaving
                else _("Plex is being linked."),
            )
        else:
            # The PIN stays for the last look booked when it was opened.
            plex.wait_on(connection, error=_("MovieBuff could not start that just now. Try again."))
    return _back(connection)
