"""Following across servers: what another server sends here to open, and a visitor sent to theirs.

Mastodon's remote interaction, both ways: ``/authorize_interaction`` is what our WebFinger names.
"""

import re
from urllib.parse import quote, urlparse

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _

from fedi.models import FediServer, is_suspended_member, server_of
from fedi.selectors import members_named
from fedi.services.domains import is_suspended
from fedi.services.links import page_for_address
from fedi.utils import absolute_url, software_named
from fedi.utils_remote import remote_profile_url
from moviebuff.throttle import client_address, log_in_first, within_budget
from users.models import get_or_create_profile

# ``name@host``, as Mastodon sends it with or without ``acct:``, or as a member writes it.
HANDLE = re.compile(r"^@?([^@\s/]+)@([^@\s/]+)$")
# Each server's follow page, as its WebFinger names it for ``ostatus.org`` subscribe; NeoDB names
# none, and opens a remote account from its search.
MASTODON_FOLLOW_PAGE = "authorize_interaction?uri={address}"
FOLLOW_PAGES = {
    **dict.fromkeys(("pleroma", "akkoma", "bookwyrm"), "ostatus_subscribe?acct={address}"),
    **dict.fromkeys(
        ("misskey", "sharkey", "firefish", "calckey", "foundkey", "cherrypick", "iceshrimp"),
        "authorize-follow?acct={address}",
    ),
    "neodb": "search?q={handle}",
}
# Servers asked what they run, a minute: by one visitor, and by all, as each read holds a worker.
ASKED_PER_VISITOR = 5
ASKED_IN_ALL = 20
# A name a server can have on the public internet: labels, a dot, a top level that is no number.
SERVER = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")


@login_required
def authorize_interaction(request: HttpRequest) -> HttpResponse:
    """Send the member to the page here of the account or post ``uri`` names."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    uri = (request.GET.get("uri") or "").strip().removeprefix("acct:")
    if handle := HANDLE.match(uri):
        page = _account_page(*handle.groups())
    elif uri.lower().startswith(("https://", "http://")):
        page = page_for_address(uri, reader=request.user, client_ip=client_address(request))
    else:
        raise Http404
    if page:
        return redirect(page)
    return render(
        request,
        "moviebuff/search_results.html",
        {"query": uri, "active_type": "all", "asked_for_a_link": True},
    )


def _account_page(username: str, host: str) -> str:
    """The page here of the account ``username@host``: a member's own, or a peer's, read there."""
    if host.lower() != urlparse(settings.ACTIVITYPUB_DOMAIN).hostname:
        return remote_profile_url(host.lower(), username)
    member = members_named([username]).get(username)
    # A member hidden from others is not confirmed here either.
    if member is None or is_suspended_member(member):
        return ""
    return reverse("actor", args=[member.username])


def remote_follow(request: HttpRequest, username: str) -> HttpResponse:
    """Send a visitor to their own server, to follow the member ``username`` from there.

    A redirection only: nothing is asked of that server from here.
    """
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    member = get_object_or_404(get_user_model(), username=username)
    if is_suspended_member(member) or not get_or_create_profile(member).fedi_enabled:
        raise Http404
    profile = reverse("actor", args=[member.username])
    server = _server_named(request.GET.get("server") or "")
    if not server:
        messages.error(request, _("Type the name of your server, like mastodon.social."))
        return redirect(profile)
    here = urlparse(settings.ACTIVITYPUB_DOMAIN).hostname
    if server == here:
        return redirect(log_in_first(profile))
    if is_suspended(f"https://{server}/"):
        messages.error(request, _("Accounts on that server can't follow from there."))
        return redirect(profile)
    page = _follow_page(request, server).format(
        address=quote(absolute_url(profile), safe=""),
        handle=quote(f"@{member.username}@{here}", safe=""),
    )
    return redirect(f"https://{server}/{page}")


def _follow_page(request: HttpRequest, server: str) -> str:
    """Where ``server`` takes a follow of an account elsewhere, by what it runs.

    Known here, or read from its NodeInfo when this page asked it, within the visitor's budget and
    the server's; otherwise taken for Mastodon.
    """
    software = FediServer.objects.filter(host=server).values_list("software", flat=True).first()
    if not software:
        # A form of ours, not a link elsewhere or a crawler: they would make this server dial.
        ours = request.headers.get("Sec-Fetch-Site", "same-origin") == "same-origin"
        software = software_named(
            server,
            may_ask=lambda: (
                ours
                and within_budget("fedi:remote-follow", client_address(request), ASKED_PER_VISITOR)
                and within_budget("fedi:remote-follow", "everyone", ASKED_IN_ALL)
            ),
        )
    return FOLLOW_PAGES.get(software.lower(), MASTODON_FOLLOW_PAGE)


def _server_named(text: str) -> str:
    """The server in ``mastodon.social``, ``@me@mastodon.social`` or a link to it; else ``""``."""
    text = text.strip().removeprefix("acct:")
    if "://" not in text:
        text = "https://" + text.rsplit("@", 1)[-1]
    server = server_of(text)
    return server if SERVER.match(server) else ""
