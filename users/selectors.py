"""Reading accounts back, for the pages that list them."""

from __future__ import annotations

from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Case, Q, Value, When
from django.urls import reverse

from fedi.models import (
    FediAccountBlock,
    FediRemoteActor,
    blocked_accounts,
    suspended_servers,
)
from fedi.utils_remote import peer_link, remote_profile_url

from .models import HIDDEN_RESTRICTIONS

# How short a search can be before it stops naming anyone in particular: two
# letters match half the members of a server, so below this only an account
# whose handle is exactly those letters is found.
NAME_MIN_LENGTH = 3


def accounts_named(words, *, host=None, limit=3) -> list[dict]:
    """Return the accounts whose handle or name holds these words.

    The one reading of accounts by name, whether the reader typed ``@paul`` or
    plain ``paul`` beside the titles: an exact handle first, then members of
    this server, then the accounts elsewhere this server already knows.
    Nothing is fetched — an account this server has never seen
    is for the ``@`` search to ask its server about.

    ``host`` keeps to one server, this one included. A member who chose not to
    be found (``fedi_discoverable``) is still
    found by their exact handle, as on Mastodon: whoever knows the address can
    reach them, nobody stumbles on them. An account elsewhere is shown as its
    page here already shows it to anyone, so never one suspended, on its own
    or with its server. Each is a dict of ``actor_id``, ``name``, ``handle``,
    ``url``, ``avatar_url`` and ``is_local``.
    """
    words = " ".join((words or "").split())
    if not words:
        return []
    here = urlparse(settings.ACTIVITYPUB_DOMAIN).hostname or ""
    host = (host or "").lower()
    found = []
    if not host or host == here:
        found += _members_named(words, here, limit=limit)
    if host != here:
        found += _known_elsewhere(words, host, here, limit=limit)
    # Each list holds its exact handle first; across the two, so does the whole.
    found.sort(key=lambda account: account["handle"].split("@")[1].lower() != words.lower())
    return found[:limit]


def _matching(words, *, handle, names) -> Q:
    """Match ``words`` against a handle field, and against names once they are long enough."""
    exact = Q(**{f"{handle}__iexact": words})
    if len(words) < NAME_MIN_LENGTH:
        return exact
    return exact | Q(**{f"{handle}__icontains": words}) | Q(**{f"{names}__icontains": words})


def _exact_first(handle, words) -> Case:
    return Case(When(**{f"{handle}__iexact": words}, then=Value(0)), default=Value(1))


def _members_named(words, here, *, limit) -> list[dict]:
    exact = Q(username__iexact=words)
    members = (
        get_user_model()
        .objects.filter(is_active=True)
        .exclude(userprofile__restriction__in=HIDDEN_RESTRICTIONS)
        .filter(_matching(words, handle="username", names="userprofile__display_name"))
        .filter(exact | Q(userprofile__fedi_discoverable=True))
        .select_related("userprofile", "fediactor")
        .order_by(_exact_first("username", words), "username")
    )
    return [
        {
            "actor_id": getattr(getattr(member, "fediactor", None), "actor_id", ""),
            "name": member.userprofile.name,
            "handle": f"@{member.username}@{here}" if here else f"@{member.username}",
            "url": reverse("user_profile_legacy", args=[member.username]),
            "avatar_url": member.userprofile.avatar_url or "",
            "is_local": True,
        }
        for member in members[:limit]
    ]


def _known_elsewhere(words, host, here, *, limit) -> list[dict]:
    actors = (
        FediRemoteActor.objects.filter(_matching(words, handle="username", names="display_name"))
        .exclude(host="")
        .exclude(host__iexact=here)
        .exclude(server__in=suspended_servers())
        .exclude(id__in=blocked_accounts(FediAccountBlock.Severity.SUSPEND))
    )
    if host:
        actors = actors.filter(host__iexact=host)
    actors = actors.order_by(_exact_first("username", words), "username", "host")[:limit]
    return [
        {
            "actor_id": actor.id,
            "name": actor.display_name or actor.username,
            "handle": f"@{actor.username}@{actor.host}",
            "url": remote_profile_url(actor.host, actor.username),
            "avatar_url": peer_link(actor.avatar_url),
            "is_local": False,
        }
        for actor in actors
    ]
