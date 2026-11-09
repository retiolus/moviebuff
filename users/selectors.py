"""Reading accounts back, for the pages that list them."""

from __future__ import annotations

from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.urls import reverse

from fedi.models import FediAccountBlock, FediRemoteActor, blocked_accounts, suspended_servers
from fedi.utils_remote import remote_profile_url

from .models import HIDDEN_RESTRICTIONS

# How short a search can be before it stops naming anyone in particular: two
# letters match half the members of a server.
NAME_MIN_LENGTH = 3


def accounts_named(words, *, limit=3) -> list[dict]:
    """Return the accounts whose handle or name holds these words, for a title search.

    Members of this server first, then accounts elsewhere that this server
    already knows — somebody here follows them, or read them — since a friend
    looked for by name is as likely to be on another server as on this one.
    Nothing is fetched: an account this server has never seen is the ``@``
    search's to find.

    Offered unasked, beside the titles a search found, so members are held to
    more than the ``@`` search holds them to: active, and letting themselves be
    found (``fedi_discoverable``). An account elsewhere is shown as its page
    here already shows it to anyone, so never one suspended, on its own or with
    its server, which has no page here. Each is a dict of ``name``, ``handle``
    and ``url``.
    """
    words = " ".join((words or "").split())
    if len(words) < NAME_MIN_LENGTH:
        return []
    here = urlparse(settings.ACTIVITYPUB_DOMAIN).hostname or ""
    members = (
        get_user_model()
        .objects.filter(is_active=True, userprofile__fedi_discoverable=True)
        .exclude(userprofile__restriction__in=HIDDEN_RESTRICTIONS)
        .filter(Q(username__icontains=words) | Q(userprofile__display_name__icontains=words))
        .select_related("userprofile")
        .order_by("username")[:limit]
    )
    found = [
        {
            "name": member.userprofile.name,
            "handle": f"@{member.username}@{here}" if here else f"@{member.username}",
            "url": reverse("user_profile_legacy", args=[member.username]),
        }
        for member in members
    ]
    if len(found) < limit:
        elsewhere = (
            FediRemoteActor.objects.filter(
                Q(username__icontains=words) | Q(display_name__icontains=words)
            )
            .exclude(host="")
            .exclude(server__in=suspended_servers())
            .exclude(id__in=blocked_accounts(FediAccountBlock.Severity.SUSPEND))
            .order_by("username", "host")[: limit - len(found)]
        )
        found += [
            {
                "name": actor.display_name or actor.username,
                "handle": f"@{actor.username}@{actor.host}",
                "url": remote_profile_url(actor.host, actor.username),
            }
            for actor in elsewhere
        ]
    return found
