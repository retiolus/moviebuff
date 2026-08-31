# =============================================================================
# File: fedi/services/webfinger.py
# Purpose: Discover remote ActivityPub actors via WebFinger.
# -----------------------------------------------------------------------------
"""WebFinger discovery helper.

Constructs an ``acct:`` URI (RFC7565) and performs a WebFinger lookup as
specified by RFC7033 §3.1.  The JSON Resource Descriptor is inspected for a
link with ``rel="self"`` whose type is ``application/activity+json`` or
``application/ld+json`` per ActivityPub's use of WebFinger.  The referenced
actor is then fetched to provide basic metadata.
"""

from __future__ import annotations

from typing import Any

import requests
from django.conf import settings
from django.http import Http404

from fedi.utils import fetch_actor

ActorInfo = dict[str, Any]


class ServerUnreachable(Http404):
    """The server was asked about an account and did not answer.

    A subclass of the not-found this used to raise for everything, so a page
    that only needs to stop still reads it as one. A page that can say more
    tells the reader which of the two happened: a server saying it has no such
    account, and a server saying nothing at all, are the same empty page and
    not the same news — and only one of them is worth trying again.
    """


def discover_actor(username: str, host: str) -> tuple[str, ActorInfo, str, str]:
    """Return actor id, actor JSON, display name and avatar URL.

    Parameters
    ----------
    username: str
        The username portion of the handle.
    host: str
        The host where the account resides.

    Returns
    -------
    tuple[str, dict, str, str]
        ``(actor_id, actor_data, display_name, avatar_url)``.

    Raises
    ------
    Http404
        If the server says it has nobody by that name.
    ServerUnreachable
        If the server could not be asked, or answered about itself instead.
    """
    resource = f"acct:{username}@{host}"
    try:
        resp = requests.get(
            f"https://{host}/.well-known/webfinger",
            params={"resource": resource},
            headers={
                "Accept": "application/jrd+json",
                "User-Agent": settings.ACTIVITYPUB_USER_AGENT,
            },
            timeout=10,
        )
    except requests.RequestException as exc:
        raise ServerUnreachable from exc
    # A WebFinger 404 is the one answer that is about the account rather than
    # about the server: it has been asked, and it says it has nobody by that
    # name (RFC7033 §4.2). Anything else it answers is about itself.
    if resp.status_code in (404, 410):
        raise Http404
    if resp.status_code != 200:
        raise ServerUnreachable
    try:
        data = resp.json()
    except ValueError as exc:
        raise ServerUnreachable from exc
    actor_id = None
    for link in data.get("links", []):
        if link.get("rel") == "self" and link.get("type") in (
            "application/activity+json",
            "application/ld+json",
        ):
            actor_id = link.get("href")
            break
    if not actor_id:
        raise Http404
    try:
        actor_data = fetch_actor(actor_id)
    except Exception as exc:
        # The account is there — this server just said so — and what it points
        # at could not be read. That is the server's side, not the reader's.
        raise ServerUnreachable from exc
    icon = actor_data.get("icon")
    avatar_url = icon.get("url", "") if isinstance(icon, dict) else ""
    display_name = actor_data.get("name") or actor_data.get("preferredUsername", username)
    return actor_id, actor_data, display_name, avatar_url
