"""Reading accounts back, for the pages that list them."""

from __future__ import annotations

from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.db.models import Q
from django.urls import reverse

from fedi.models import FediRemoteActor
from fedi.utils_remote import remote_profile_url

from .models import SignUpRequest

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
    here already shows it to anyone. Each is a dict of ``name``, ``handle`` and
    ``url``.
    """
    words = " ".join((words or "").split())
    if len(words) < NAME_MIN_LENGTH:
        return []
    here = urlparse(settings.ACTIVITYPUB_DOMAIN).hostname or ""
    members = (
        get_user_model()
        .objects.filter(is_active=True, userprofile__fedi_discoverable=True)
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


def waiting(username: str, raw_password: str) -> bool:
    """Whether that name and password are a sign-up no moderator has answered yet.

    Asked only once signing in has failed, and only with the password: whether a
    name is waiting is nobody's business but its applicant's.
    """
    # Several, when two spellings of one name were asked for at the same moment.
    asked = list(SignUpRequest.objects.filter(username__iexact=username or ""))
    if not asked:
        # Hashed all the same: a sign-in that takes longer for a waiting name than
        # for any other would tell a stranger which names are waiting.
        make_password(raw_password or "")
        return False
    return any(check_password(raw_password or "", request.password) for request in asked)
