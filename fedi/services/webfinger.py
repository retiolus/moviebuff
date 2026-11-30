"""WebFinger discovery of remote ActivityPub actors.

Takes the ``rel="self"`` link of type ``application/activity+json`` or ``application/ld+json``.
"""

from __future__ import annotations

from typing import Any

import requests
from django.http import Http404

from fedi.services.pieces import listed
from fedi.utils import fetch_actor, webfinger_document
from fedi.utils_remote import display_name_in, peer_link

ActorInfo = dict[str, Any]


class ServerUnreachable(Http404):
    """The server was asked about an account and did not answer.

    A subclass of the not-found; only "no answer" is worth retrying.
    """


def discover_actor(username: str, host: str) -> tuple[str, ActorInfo, str, str]:
    """Return ``(actor_id, actor_data, display_name, avatar_url)`` for ``username`` at ``host``.

    Raises Http404 for no such name, ServerUnreachable when the server could not be asked.
    """
    resource = f"acct:{username}@{host}"
    try:
        status, data = webfinger_document(host, resource)
    except requests.RequestException as exc:
        raise ServerUnreachable from exc
    # A WebFinger 404 is the one answer about the account (RFC7033 §4.2); anything else is
    # about the server.
    if status in (404, 410):
        raise Http404
    if status != 200:
        raise ServerUnreachable
    if not data:
        raise ServerUnreachable
    actor_id = None
    for link in listed(data.get("links")):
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
        # The account is there — this server just said so — and what it points at could not be
        # read. That is the server's side, not the reader's.
        raise ServerUnreachable from exc
    icon = actor_data.get("icon")
    avatar_url = peer_link(icon.get("url")) if isinstance(icon, dict) else ""
    display_name = display_name_in(actor_data) or username
    return actor_id, actor_data, display_name, avatar_url
