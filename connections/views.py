"""The buttons a member wires their own media server up with, and the address it calls.

Two kinds of request arrive here and they have nothing in common but this file.
Most of them are a member in a browser: signed in, on their server's page,
pressing a button. Those are thin the way views here are — work out who is
asking, check that the row is theirs, hand the rest to
:mod:`connections.services`, and come back to the page they were pressed on.
Come back to it by redirect, except where what was typed has to come back too:
a form with a complaint on it is drawn again rather than thrown away and
announced from the top of a fresh page.

The last is a machine in somebody's living room, and everything careful below
is about that one. It arrives with no session, no CSRF token and nobody signed
in, so the secret in its address is the whole of what it has to say who it
speaks for. It also cannot be kept waiting: a media server whose hook hangs
spends a member's evening tripping over its own timeouts, and one that gets an
error retries until it gives up. So it is answered in two queries — find the
connection, write the body down, say 202 — and everything that could be slow or
wrong happens afterwards in a task, where nobody is sitting in front of it.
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
from django.views.decorators.http import require_POST

from connections import ingest, known_services, selectors, services, tasks
from connections.forms import BrowseAddressForm, SwitchesForm, pair_form_for, pull_form_for
from connections.models import MediaServerConnection
from connections.rows import form_ids
from connectors.media_server import UnreachableServer
from imports.selectors import unfinished_job
from moviebuff.bring_from import render_page
from moviebuff.throttle import client_address, within_budget

# How many codes one address may spend in a minute. Small on purpose and for a
# different reason from every other budget here: a code is eight characters, and
# what this bounds is somebody trying them. Eight hundred billion of them against
# a window of fifteen minutes is already far out of reach, and this is what stops
# that arithmetic being done a thousand times a second anyway.
#
# Counted per client address, which is all an anonymous caller is. A member's own
# server spends exactly one code, once, so nobody legitimate ever comes near it.
BIND_BUDGET = "connections:bind"
BIND_RATELIMIT = 10

# How many events one connection may send in a minute. It has to clear a burst:
# a member who marks a whole season played sends one event per episode within
# the same second, and there is nothing wrong with them. What it bounds is the
# other case — a hook left on every progress tick, or an address that got out —
# where each request costs a row and a task for nothing.
#
# Counted per connection, which is the only count that means anything here. The
# address a hook arrives from is whatever a home connection was given this week,
# or a proxy's, or one shared by a whole building; the connection is exactly the
# thing whose rows and tasks a burst costs, and the thing a member can change the
# address of when one goes wrong.
HOOK_RATELIMIT = 120
HOOK_BUDGET = "connections:hook"

# How many backfills one member may ask for in a minute. Far and away the most
# expensive thing under this prefix: each one dials an address they chose, up to
# fifty times, and holds a worker while it does. A member starting a backfill
# does it once and then reviews what came back, so a handful a minute is beyond
# generous for the honest case and is the whole of the answer to the other —
# where a slow address is pointed at this server on purpose, one tab per press.
PULL_RATELIMIT = 4
PULL_BUDGET = "connections:pull"


def _back(connection):
    """Come back to the page of the service that was pressed."""
    return redirect("bring_from", key=connection.service)


def _import_waiting(request, connection) -> bool:
    """Say so and answer ``True`` when an import is already waiting on the member.

    Checked before a form is judged: the page draws the waiting import in place
    of every way in, so a complaint drawn beside a field would be drawn nowhere.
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

    A member never presses anything that only makes a connection: they ask for a
    code, or for their library, and the connection is what those need first. So
    the page sends here, naming the gesture in ``then``, until there is one; once
    there is, it sends to that gesture's own address.

    The kind comes from the address and is checked against the register before
    anything is written. Taken on trust it would be a way of putting any string
    at all into the column — a connection this code has no description for, no
    switches for and no reader for, drawn as a nameless page with a secret
    behind it. An unknown kind is a 404 rather than a message, because
    nothing on the page offers one and the only way to ask for one is by hand.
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
    # Nothing here can fail to validate — optional checkboxes have nothing to be
    # wrong about — but the form is still what the fields are read through,
    # because it is the list of which fields there are. Which is also the list of
    # what this kind of server can be asked: a column belonging to some other
    # kind is not among them, and so is not something this POST can reach.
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

    Its own address rather than a field on the switches form next door, because
    the two say different kinds of thing. Those govern what a member's server may
    write to their account; this one governs nothing at all — it is where a link
    on their own pages points, and an empty one is how they say they want no
    link.

    A complaint is drawn beside the field the way the fetch form's is, and for a
    weaker version of the same reason: nothing typed here is a credential, but a
    redirect would still throw away the address that was wrong and leave a member
    retyping it from memory to find out what was wrong with it.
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

    Nothing else can be revoked: the address is the whole of the hook's
    authentication, so the old one stops being anything the moment a new one
    exists. That also means the member's server goes quiet until they have gone
    and told it the new address, which is why this says so rather than
    congratulating them.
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
    # To the tab rather than the server's page, which may not exist any more: a
    # kind taken out of the register has a page only while a connection holds it.
    return redirect(f"{reverse('settings')}?tab=connections")


@login_required
@require_POST
def connection_pull(request, pk):
    """Ask the member's server for their library once, and hand the fetch to a worker.

    This is the only half of a connection that leaves this building, and it is
    deliberately the shape of an upload rather than of a sync: what it fetches
    becomes an ordinary import, reviewed on the ordinary import page, written
    only once the member has looked at it. There is no second review screen here
    for the same reason there is no second import model.

    Nothing is dialled from here. A library is up to fifty requests to an address
    somebody outside chose, under a deadline longer than gunicorn's own patience,
    so this arms the connection and stops — see
    :func:`connections.services.arm_backfill` for why the member's key goes onto
    their own row rather than into the task's arguments.

    A fetch already on its way is refused, and what makes that fair is that the
    state it is refused on expires. Arming over a running fetch writes a second
    key onto the row, and whichever of the two runs reaches the key first decides
    which of them the other quietly loses — two libraries asked for, one import
    filed, and a sentence about neither. The member's remedy is not to press
    twice: it is that
    :attr:`connections.models.MediaServerConnection.is_pulling` stops being true
    once a fetch is old enough to have died, at which point the panel hands the
    form back and this lets them through again. A worker killed outright never
    runs the ``finally`` that clears the stamp, so something had to.
    """
    return _pull(request, _own(request, pk))


def _pull(request, connection):
    service = known_services.service_named(connection.service)
    form = pull_form_for(service, request.POST, auto_id=form_ids(connection.service))
    if form is None:
        # A kind of server this one cannot go and ask. Nothing on the panel
        # offers this, so a request that reached it was made by hand, and the
        # honest answer is that the address is not there for this connection.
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
        # Rendered rather than redirected: the complaint belongs beside the field
        # that caused it, and what a redirect drops here includes a key that no
        # browser will put back.
        return render_page(request, connection.service, pull_form=form)
    services.arm_backfill(
        connection,
        base_url=form.cleaned_data["base_url"],
        token=form.cleaned_data["token"],
        remote_user_id=form.cleaned_data["remote_user_id"],
    )
    if not tasks.queue_pull(connection):
        # Disarmed by the queueing itself, key included, so the panel offers the
        # button again instead of claiming to be fetching something nothing is.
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

    The road that needs nothing of their server at all — not an address, not a
    key, not for it to be reachable from here. Their server runs a plugin of
    ours; what it is missing is only where to post, and this code is how it comes
    to be told without anybody typing a secret.

    Which makes it the one road that works for a media server on a home network.
    Every other way in this file ends with this server dialling theirs, and a
    machine behind a domestic router cannot be dialled — it can only ever call
    out.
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

    The only address in this project a member's *server* calls without a secret
    already in hand, and the code is what stands in for one. It is short because
    somebody types it, single-use because spending it is a conditional update,
    and short-lived because it is carried across a room rather than kept.

    No session, no CSRF, and deliberately: what calls this is a plugin on a
    machine somewhere on the internet, which has no cookie of ours and never
    will. What it does have is the code, and the code is the whole of the
    authentication — which is why the budget above is tight and why a refusal
    says nothing about whether a code merely lapsed or never existed.

    The account on the far side is written from what the plugin says, and that is
    not a hole: the plugin reads it off the claim its own server put on the
    request, so it is the member's own account by construction. What it protects
    against is afterwards — every event arriving later that names a different
    account is refused.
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
        # Where the member's browser was when it pressed Connect, which their own
        # server reads off the request rather than asking anybody to type. Judged
        # before it is kept, since a caller here has proved nothing but a code.
        browse_url=asked.get("browse_url", ""),
    )
    if connection is None:
        # One answer for a code that never existed, one that lapsed, and one
        # already spent. Telling them apart would turn this into an oracle for
        # somebody working through the alphabet.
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

    The road for everybody who is not an administrator of the Jellyfin they watch
    on, which is most people watching on somebody else's. A key cannot be made
    without a dashboard, and a dashboard cannot be opened without being an
    administrator; a code needs neither, because the approving happens on their
    side by somebody already signed in.

    Two things here break the rule that this server never dials out from a
    request, and they are allowed to because of what they buy. A code is worth
    having only while the member is looking at the page it appears on — one
    handed over by a worker two minutes later is six characters shouted at
    somebody who has closed the tab. So the call is made here, with the shortest
    read this project uses, against an address already judged public and https by
    the form. The library fetch that follows is still a worker's, and still for
    the same reasons as ever.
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
        # The connector's own sentence, in English, passed through the way the
        # address field passes one through: only it knows whether Quick Connect
        # was switched off, the server is too old, or nothing answered at all,
        # and a member acts differently on each.
        messages.error(request, str(refusal))
        return _back(connection)
    messages.success(request, _("Your server gave a code. Approve it there, then come back here."))
    return _back(connection)


@login_required
@require_POST
def connection_claim(request, pk):
    """Check whether the member has approved the code, and start the fetch if so.

    Three answers and three different remedies, which is why the question is put
    to their server rather than guessed from a failed trade. Not yet approved
    means press again once you have; run out means ask for another; approved
    means the fetch is on its way and the panel says so.

    What is armed is a stamp and nothing else. The secret stays on the row for
    the worker to claim and spend, so the token it becomes is never written down
    here at all — see :func:`connections.services._credentials_for`.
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
        messages.error(request, str(refusal))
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

    The identity of the member comes from the secret in the URL, never from the
    payload. Whatever the body claims about who watched — a user id, a name, a
    server — is a claim by a machine this one cannot authenticate, and acting on
    it would let anybody holding one member's address write to another member's
    account. The secret picks the account; the payload is only ever evidence
    about what happened on it, and :func:`connections.ingest.process` is where
    it is weighed.

    An unknown secret and a connection that has been deleted are the same 404,
    so nothing answered here says whether a secret exists.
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

    # Handed the headers whole: which of them is worth writing beside a member's
    # viewing is settled by the allowlist in :func:`connections.ingest.receive`,
    # and a second opinion here would only be a blocklist of the same thing.
    ingest.receive(connection, body, dict(request.headers))
    # No page, and nothing said back. What is on the other end of this is a media
    # server, which wants a status code and would throw a rendered answer away.
    return HttpResponse(status=202)
