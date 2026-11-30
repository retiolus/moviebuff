"""Accounts of other servers, for whoever moderates them: the list, one account, its block."""

import re
from urllib.parse import unquote, urlencode, urlsplit

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from fedi.models import FediAccountBlock
from fedi.selectors import described_account
from fedi.services.accounts import is_removed
from fedi.utils_remote import is_local_iri
from fedi.views_blocks import page_of as member_page
from moviebuff.pagination import page_of, paged_render

from ..access import can, staff_required
from ..forms_accounts import AccountBlockForm, PostRemoveForm
from ..forms_reports import NoteForm
from ..models import Capability
from ..sections import sections_for
from ..selectors_accounts import (
    ACCOUNT_SORTS,
    ACCOUNT_STATES,
    account_figures,
    account_handle,
    account_history,
    account_known,
    account_list,
    account_notes,
    account_of,
    account_rows,
    held_post,
    open_reports_about,
    recent_answers,
    recent_posts,
    removed_posts,
    server_has_page,
)
from ..services.remote_accounts import (
    account_block,
    account_note_add,
    account_purge,
    account_unblock,
    post_remove,
    post_restore,
)
from ..services.servers import PurgeRefused
from .choices import one_of
from .log import lines_shown
from .members import member_accounts

PER_PAGE = 50
SEARCH_MAX = 200
ID_MAX = 500
ADDRESS = re.compile(r"https://[^\s\x00]+")
# The post a moderator just removed, offered back once on the account's page.
JUST_REMOVED = "moderation_post_removed"


def _account(request):
    """The account the address names by ``id``, or ``Http404`` for one this server knows nothing of.

    Accounts of this server are no business of this tab.
    """
    asked = request.GET.get("id", "")
    if len(asked) > ID_MAX or not ADDRESS.fullmatch(asked) or is_local_iri(asked):
        raise Http404
    account = account_of(asked)
    if not account_known(account.address):
        raise Http404
    return account


def _page_url(account, anchor: str = "") -> str:
    return f"{reverse('moderation_remote_account')}?{urlencode({'id': account.address})}{anchor}"


@staff_required(Capability.MANAGE_FEDERATION, Capability.MANAGE_USERS)
def moderation_accounts(request):
    """List the accounts of this server or of others, whichever the reader asks for and may open."""
    scope = request.GET.get("scope", "")
    if scope not in ("local", "remote"):
        scope = "remote" if can(request.user, Capability.MANAGE_FEDERATION) else "local"
    if scope == "local":
        if not can(request.user, Capability.MANAGE_USERS):
            raise PermissionDenied
        return member_accounts(request)
    if not can(request.user, Capability.MANAGE_FEDERATION):
        raise PermissionDenied
    asked = request.GET
    state = one_of(request, "state", ACCOUNT_STATES)
    # A NUL is no text anybody typed, and PostgreSQL refuses it in a query.
    words = asked.get("q", "").replace("\x00", "").strip()[:SEARCH_MAX]
    server = asked.get("server", "").replace("\x00", "").strip().lower()[:SEARCH_MAX]
    server = server.removeprefix("https://").strip("/")
    followed = asked.get("followed") == "1"
    sort = one_of(request, "sort", ACCOUNT_SORTS, "seen")
    accounts = account_list(state=state, words=words, server=server, followed=followed, sort=sort)
    page, next_page_url = page_of(request, accounts, PER_PAGE)
    return paged_render(
        request,
        "moderation/accounts.html",
        "moderation/partials/account_rows.html",
        {
            "sections": sections_for(request.user, "accounts"),
            "scope": "remote",
            "may_local": can(request.user, Capability.MANAGE_USERS),
            "may_remote": True,
            "rows": account_rows(page.object_list),
            "next_page_url": next_page_url,
            "state": state,
            "words": words,
            "server": server,
            "followed": followed,
            "sort": sort,
        },
    )


@staff_required(Capability.MANAGE_FEDERATION)
def moderation_remote_account(request):
    return _account_page(request, _account(request))


def _account_page(request, account, *, note_form=None):
    who = described_account(account.address)
    figures = account_figures(account)
    history = lines_shown(account_history(account.address))
    return render(
        request,
        "moderation/account.html",
        {
            "account": account,
            "handle": account_handle(account),
            "name": account.actor.display_name if account.actor else "",
            "avatar": who["avatar_url"],
            "member_page": member_page(who) if account.actor and who["actionable"] else "",
            "server": account.server,
            "server_has_page": server_has_page(account.server),
            "figures": figures,
            "open_reports": list(open_reports_about(account).order_by("created_at", "pk")),
            "posts": recent_posts(account),
            "answers": recent_answers(account),
            "removed": removed_posts(account),
            "just_removed": _just_removed(request, account),
            "notes": list(account_notes(account.address)),
            "note_form": note_form or NoteForm(),
            "history": history,
            "may_open_servers": True,
            "may_open_reports": can(request.user, Capability.MANAGE_REPORTS),
        },
        status=400 if note_form is not None else 200,
    )


@staff_required(Capability.MANAGE_FEDERATION)
def moderation_remote_account_block(request):
    """Limit or suspend an account, or change how it is kept."""
    account = _account(request)
    severity = request.GET.get("severity")
    if severity not in FediAccountBlock.Severity.values and account.block:
        severity = account.block.severity
    initial = {
        "severity": severity if severity in FediAccountBlock.Severity.values else None,
        "reason": account.block.reason if account.block else "",
    }
    form = AccountBlockForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        changed = account_block(by=request.user, actor_id=account.address, **form.cleaned_data)
        if changed:
            messages.success(
                request, _("Saved: %(handle)s is kept away.") % {"handle": account_handle(account)}
            )
        else:
            messages.info(request, _("Nothing changed: it was already kept that way."))
        return redirect(_page_url(account))
    return render(
        request,
        "moderation/account_block.html",
        {"account": account, "handle": account_handle(account), "form": form},
        status=400 if form.errors else 200,
    )


@staff_required(Capability.MANAGE_FEDERATION)
def moderation_remote_account_unblock(request):
    account = _account(request)
    if request.method == "POST":
        if account_unblock(by=request.user, actor_id=account.address):
            messages.success(
                request,
                _("%(handle)s is let back. The follows a suspension cut stay cut.")
                % {"handle": account_handle(account)},
            )
        else:
            messages.info(request, _("It was not kept away."))
        return redirect(_page_url(account))
    if account.block is None:
        raise Http404
    return render(
        request,
        "moderation/account_unblock.html",
        {"account": account, "handle": account_handle(account)},
    )


@staff_required(Capability.MANAGE_FEDERATION)
def moderation_remote_account_purge(request):
    account = _account(request)
    if request.method == "POST":
        try:
            account_purge(by=request.user, actor_id=account.address)
        except PurgeRefused:
            messages.error(request, _("Only a suspended account can be purged."))
        else:
            messages.success(
                request,
                _("What %(handle)s left here is being forgotten. It may take a few minutes.")
                % {"handle": account_handle(account)},
            )
        return redirect(_page_url(account))
    if account.block is None or account.block.severity != FediAccountBlock.Severity.SUSPEND:
        raise Http404
    return render(
        request,
        "moderation/account_purge.html",
        {
            "account": account,
            "handle": account_handle(account),
            "figures": account_figures(account),
        },
    )


def _just_removed(request, account) -> str:
    """The post this moderator removed a moment ago from the account, if it still is."""
    asked = request.session.pop(JUST_REMOVED, None)
    if not isinstance(asked, dict) or asked.get("account") != account.address:
        return ""
    note_id = asked.get("note")
    return note_id if isinstance(note_id, str) and is_removed(note_id) else ""


@staff_required(Capability.MANAGE_FEDERATION)
def moderation_remote_account_post_remove(request):
    """Show a post or an answer of the account, then put it out of sight once asked to."""
    account = _account(request)
    note_id = request.GET.get("post", "")[:ID_MAX]
    post = held_post(account, note_id)
    if post is None:
        raise Http404
    if is_removed(note_id):
        messages.info(request, _("That post was already out of sight."))
        return redirect(_page_url(account, "#removed"))
    form = PostRemoveForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        done = post_remove(
            by=request.user,
            actor_id=account.address,
            note_id=note_id,
            note=form.cleaned_data["note"],
        )
        if done:
            request.session[JUST_REMOVED] = {"account": account.address, "note": note_id}
        elif done is None:
            messages.error(request, _("This server holds no such post of that account."))
        else:
            messages.info(request, _("That post was already out of sight."))
        return redirect(_page_url(account))
    return render(
        request,
        "moderation/account_post_remove.html",
        {
            "account": account,
            "account_url": _page_url(account),
            "handle": account_handle(account),
            "post": post,
            "form": form,
        },
        status=400 if form.errors else 200,
    )


def _back(request, account) -> str:
    """Where a restore made from a log line goes back to: a page of this area, or the account's."""
    asked = request.POST.get("back", "")
    # A browser reads "..", spelled however, as a step out of the area.
    steps = unquote(urlsplit(asked).path).replace("\\", "/").split("/")
    if (
        asked.startswith(reverse("moderation_home"))
        and "." not in steps
        and ".." not in steps
        and url_has_allowed_host_and_scheme(
            asked, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        )
    ):
        return asked
    return _page_url(account, "#posts")


@staff_required(Capability.MANAGE_FEDERATION)
@require_POST
def moderation_remote_account_post(request):
    """Show a removed post or answer of the account again."""
    account = _account(request)
    if request.POST.get("action") != "restore":
        raise Http404
    note_id = request.POST.get("note", "")[:ID_MAX]
    if post_restore(by=request.user, actor_id=account.address, note_id=note_id):
        messages.success(request, _("The post can be seen again."))
    else:
        messages.info(request, _("That post was not removed."))
    return redirect(_back(request, account))


@staff_required(Capability.MANAGE_FEDERATION)
@require_POST
def moderation_remote_account_note(request):
    account = _account(request)
    form = NoteForm(request.POST)
    if not form.is_valid():
        return _account_page(request, account, note_form=form)
    account_note_add(by=request.user, actor_id=account.address, text=form.cleaned_data["text"])
    messages.success(request, _("Note added."))
    return redirect(_page_url(account, "#notes"))
