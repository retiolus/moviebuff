"""The panel a member wires their own media server up from, and the address it calls.

Two kinds of request arrive here and they have nothing in common but this file.
Five of them are a member in a browser: signed in, on the Connections panel,
pressing a button. Those are thin the way views here are — work out who is
asking, check that the row is theirs, hand the rest to
:mod:`connections.services`, and come back to the panel they were pressed on.
Come back to it by redirect, except where what was typed has to come back too:
one of them carries a form, and a form with a complaint on it is drawn again
rather than thrown away and announced from the top of a fresh page.

The sixth is a machine in somebody's living room, and everything careful below
is about that one. It arrives with no session, no CSRF token and nobody signed
in, so the secret in its address is the whole of what it has to say who it
speaks for. It also cannot be kept waiting: a media server whose hook hangs
spends a member's evening tripping over its own timeouts, and one that gets an
error retries until it gives up. So it is answered in two queries — find the
connection, write the body down, say 202 — and everything that could be slow or
wrong happens afterwards in a task, where nobody is sitting in front of it.
"""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from connections import ingest, selectors, services, tasks
from connections.forms import PullForm, SwitchesForm
from connections.models import MediaServerConnection
from imports.selectors import unfinished_job
from moviebuff.throttle import within_budget

# Which panel of Settings these views belong to, and so where all but one of
# them come back to. Named once because a redirect that forgets the tab lands a
# member on the account panel, several screens away from the button they pressed.
PANEL = "connections"

# The page this panel is one tab of. Named from here because a form that came
# back with a complaint on it has to be redrawn where it was typed, and the only
# thing that draws it is the settings page next door.
SETTINGS_TEMPLATE = "users/settings.html"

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


def _panel():
    """Come back to the panel that was pressed, rather than to the first tab."""
    return redirect(f"{reverse('settings')}?tab={PANEL}")


def panel(user, *, pull_form=None) -> dict:
    """What the Connections panel is drawn from, whoever is drawing it.

    It lives here rather than with the settings view that includes it because
    there are two callers and only one of them is that view. The other is a pull
    form that came back with something wrong on it: answering that with a
    redirect throws away both the complaint and what was typed, and one of the
    two fields is a key no browser will fill back in — so a mistyped address
    would cost a member a walk back to their server's dashboard.

    The events are read only when there is a connection, and both lists come back
    empty rather than absent either way, so the template asks one question and
    not three.
    """
    connection = selectors.connection_of(user)
    return {
        "pull_form": pull_form if pull_form is not None else PullForm(),
        "connection": connection,
        "unresolved_events": selectors.unresolved_events(connection, limit=5) if connection else [],
        "recent_events": selectors.recent_events(connection, limit=5) if connection else [],
    }


def _own(request, pk) -> MediaServerConnection:
    """Return the member's own connection, or 404. An id is not an access control."""
    return get_object_or_404(MediaServerConnection, pk=pk, user=request.user)


@login_required
@require_POST
def connection_start(request):
    """Make the member a connection, and with it the address their server calls."""
    services.connect(request.user)
    return _panel()


@login_required
@require_POST
def connection_save(request, pk):
    """Keep what the member lets their server write here."""
    connection = _own(request, pk)
    form = SwitchesForm(request.POST)
    # Nothing here can fail to validate — four optional checkboxes have nothing
    # to be wrong about — but the form is still what the fields are read through,
    # because it is the list of which fields there are.
    form.is_valid()
    switches = list(form.fields)
    for field in switches:
        setattr(connection, field, bool(form.cleaned_data.get(field)))
    connection.save(update_fields=[*switches, "updated_at"])
    messages.success(request, _("Settings saved."))
    return _panel()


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
    return _panel()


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
    return _panel()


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
    connection = _own(request, pk)
    if not within_budget(PULL_BUDGET, request.user.pk, PULL_RATELIMIT):
        messages.error(
            request,
            _("That has been asked for several times already. Give it a minute and try again."),
        )
        return _panel()
    if connection.is_pulling:
        messages.error(
            request,
            _(
                "Your library is already being fetched. If nothing has arrived in a quarter of "
                "an hour, this page will offer to ask again."
            ),
        )
        return _panel()
    form = PullForm(request.POST)
    if not form.is_valid():
        # Rendered rather than redirected, the way the account panel answers a
        # form it cannot accept: the complaint belongs beside the field that
        # caused it, and what a redirect drops here includes a key that no
        # browser will put back.
        return render(
            request,
            SETTINGS_TEMPLATE,
            {"tab": PANEL, **panel(request.user, pull_form=form)},
        )
    if unfinished_job(request.user) is not None:
        messages.error(
            request,
            _("Finish or discard the import you already have before starting another."),
        )
        return _panel()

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
        return _panel()
    messages.success(
        request,
        _(
            "Your library is being fetched. When it has arrived it waits on the Import tab, "
            "where you look at it before anything is written to your account."
        ),
    )
    return _panel()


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
