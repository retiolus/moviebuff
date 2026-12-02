"""An account or a post found on another server, opened here to follow or answer it.

Mastodon's remote interaction: the address our WebFinger names as ``ostatus.org`` subscribe.
"""

import re
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse

from fedi.models import is_suspended_member
from fedi.selectors import members_named
from fedi.services.links import page_for_address
from fedi.utils_remote import remote_profile_url
from moviebuff.throttle import client_address

# ``name@host``, as Mastodon sends it with or without ``acct:``, or as a member writes it.
HANDLE = re.compile(r"^@?([^@\s/]+)@([^@\s/]+)$")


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
