"""Other servers, for whoever moderates them: the list, one server, its block, its deliveries."""

from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from fedi.forms import HOST_NAME, DomainBlockForm
from fedi.models import FediDomainBlock, FediServer, host_name
from fedi.services.domains import purgeable_hosts
from moviebuff.pagination import page_of, paged_render

from ..access import can, staff_required
from ..forms_reports import NoteForm
from ..models import Capability
from ..sections import sections_for
from ..selectors_servers import (
    SERVER_SORTS,
    SERVER_STATES,
    blocks_covering,
    server_figures,
    server_history,
    server_list,
    software_names,
)
from ..services.servers import (
    PurgeRefused,
    delivery_restart,
    delivery_stop,
    domain_block_save,
    domain_purge,
    domain_unblock,
    server_note_add,
)
from .choices import one_of
from .log import shown

PER_PAGE = 50
SEARCH_MAX = 200


def _host(host: str, *, for_a_block: bool = True) -> str:
    """``host`` as :func:`fedi.models.server_of` spells it, or ``Http404``.

    A block is on a name; a server this one met may be known by an address or a
    name no block could take, and still has a page.
    """
    try:
        spelled = host_name(host)
    except ValueError as err:
        raise Http404 from err
    if spelled != host or (for_a_block and not HOST_NAME.fullmatch(host)):
        raise Http404
    return host


def _known(host: str) -> str:
    """``host`` if this server has a record of it or a block reaches it, else ``Http404``."""
    host = _host(host, for_a_block=False)
    if not FediServer.objects.filter(host=host).exists() and not blocks_covering(host):
        raise Http404
    return host


@staff_required(Capability.MANAGE_FEDERATION)
def moderation_servers(request):
    asked = request.GET
    state = one_of(request, "state", SERVER_STATES)
    words = asked.get("q", "").replace("\x00", "").strip()[:SEARCH_MAX]
    softwares, software, sort = [], "", "accounts"
    if asked.get("view") == "blocks":
        rows, template, partial = FediDomainBlock.objects.all(), "blocks", "block_rows"
    else:
        softwares = software_names()
        software = one_of(request, "software", softwares)
        sort = one_of(request, "sort", SERVER_SORTS, "accounts")
        rows = server_list(state=state, words=words, software=software, sort=sort)
        template, partial = "servers", "server_rows"
    page, next_page_url = page_of(request, rows, PER_PAGE)
    return paged_render(
        request,
        f"moderation/{template}.html",
        f"moderation/partials/{partial}.html",
        {
            "sections": sections_for(request.user, "servers"),
            "rows": page.object_list,
            "next_page_url": next_page_url,
            "state": state,
            "words": words,
            "softwares": softwares,
            "software": software,
            "sort": sort,
        },
    )


@staff_required(Capability.MANAGE_FEDERATION)
def moderation_server(request, host):
    return _server_page(request, _host(host, for_a_block=False))


def _server_page(request, host, *, note_form=None):
    server = FediServer.objects.filter(host=host).first()
    covering = blocks_covering(host)
    severe = next((b for b in covering if b.severity != FediDomainBlock.Severity.NOOP), None)
    history = list(server_history(host, [block.domain for block in covering]))
    # A page for whatever the log still names, after its server and its block went.
    if server is None and not covering and not history:
        raise Http404
    return render(
        request,
        "moderation/server.html",
        {
            "host": host,
            "server": server,
            "covering": covering,
            "severe": severe,
            "own_block": next((b for b in covering if b.domain == host), None),
            "figures": server_figures([host]),
            "notes": list(server.notes.all()) if server else [],
            "note_form": note_form or NoteForm(),
            "history": [shown(line) for line in history],
            "may_open_servers": True,
            "may_open_reports": can(request.user, Capability.MANAGE_REPORTS),
        },
        status=400 if note_form is not None else 200,
    )


@staff_required(Capability.MANAGE_FEDERATION)
def moderation_server_block(request, host=None):
    """Block a server, or change how it is blocked: ``host`` names the block's own domain."""
    block = get_object_or_404(FediDomainBlock, domain=_host(host)) if host else None
    if block is None and host is None:
        initial = {"domain": request.GET.get("domain", "")[:253]}
    else:
        initial = {}
    form = DomainBlockForm(request.POST or None, instance=block, initial=initial)
    if request.method == "POST" and form.is_valid():
        fields = {name: form.cleaned_data[name] for name in form.Meta.fields if name != "domain"}
        saved = domain_block_save(by=request.user, domain=form.cleaned_data["domain"], **fields)
        messages.success(request, _("Block saved."))
        return redirect("moderation_server", host=saved.domain)
    return render(
        request,
        "moderation/server_block.html",
        {"form": form, "domain_block": block},
        status=400 if form.errors else 200,
    )


@staff_required(Capability.MANAGE_FEDERATION)
def moderation_server_unblock(request, host):
    block = get_object_or_404(FediDomainBlock, domain=_host(host))
    if request.method == "POST":
        domain_unblock(by=request.user, domain=block.domain)
        messages.success(
            request,
            _("%(domain)s is no longer blocked. The follows its suspension cut stay cut.")
            % {"domain": block.domain},
        )
        return redirect("moderation_servers")
    return render(request, "moderation/server_unblock.html", {"domain_block": block})


@staff_required(Capability.MANAGE_FEDERATION)
def moderation_server_purge(request, host):
    block = get_object_or_404(FediDomainBlock, domain=_host(host))
    if request.method == "POST":
        try:
            domain_purge(by=request.user, domain=block.domain)
        except PurgeRefused:
            messages.error(request, _("Only a suspended server can be purged."))
        else:
            messages.success(
                request,
                _("What %(domain)s left here is being forgotten. It may take a few minutes.")
                % {"domain": block.domain},
            )
        return redirect("moderation_server", host=block.domain)
    if block.severity != FediDomainBlock.Severity.SUSPEND:
        raise Http404
    return render(
        request,
        "moderation/server_purge.html",
        {"domain_block": block, "figures": server_figures(purgeable_hosts(block.domain))},
    )


@staff_required(Capability.MANAGE_FEDERATION)
@require_POST
def moderation_server_delivery(request, host):
    host = _known(host)
    action = request.POST.get("action")
    if action == "stop":
        if delivery_stop(by=request.user, host=host):
            messages.success(request, _("Deliveries to %(host)s are stopped.") % {"host": host})
        else:
            messages.info(
                request, _("Deliveries to %(host)s were already stopped.") % {"host": host}
            )
    elif action == "restart":
        if delivery_restart(by=request.user, host=host):
            messages.success(request, _("Deliveries to %(host)s start again.") % {"host": host})
        else:
            messages.info(request, _("Deliveries to %(host)s were not stopped.") % {"host": host})
    else:
        raise Http404
    return redirect("moderation_server", host=host)


@staff_required(Capability.MANAGE_FEDERATION)
@require_POST
def moderation_server_note(request, host):
    host = _known(host)
    form = NoteForm(request.POST)
    if not form.is_valid():
        return _server_page(request, host, note_form=form)
    server_note_add(by=request.user, host=host, text=form.cleaned_data["text"])
    messages.success(request, _("Note added."))
    return redirect("moderation_server", host=host)
