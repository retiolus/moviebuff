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

from typing import Tuple, Dict, Any

import requests
from django.http import Http404
from django.conf import settings

from fedi.utils import fetch_actor


ActorInfo = Dict[str, Any]


def discover_actor(username: str, host: str) -> Tuple[str, ActorInfo, str, str]:
    """Return actor id, actor JSON, display name and avatar URL.

    Parameters
    ----------
    username: str
        The username portion of the handle.
    host: str
        The host where the account resides.

    Returns
    -------
    Tuple[str, dict, str, str]
        ``(actor_id, actor_data, display_name, avatar_url)``.

    Raises
    ------
    Http404
        If discovery fails or the actor cannot be fetched.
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
    except requests.RequestException as exc:  # pragma: no cover
        raise Http404 from exc
    if resp.status_code != 200:
        raise Http404
    data = resp.json()
    actor_id = None
    for link in data.get("links", []):
        if (
            link.get("rel") == "self"
            and link.get("type") in ("application/activity+json", "application/ld+json")
        ):
            actor_id = link.get("href")
            break
    if not actor_id:
        raise Http404
    try:
        actor_data = fetch_actor(actor_id)
    except Exception as exc:  # pragma: no cover
        raise Http404 from exc
    icon = actor_data.get("icon")
    avatar_url = icon.get("url", "") if isinstance(icon, dict) else ""
    display_name = actor_data.get("name") or actor_data.get("preferredUsername", username)
    return actor_id, actor_data, display_name, avatar_url
