"""Reading accounts back, for the pages that list them."""

from __future__ import annotations

from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Case, Count, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce
from django.urls import reverse

from fedi.models import (
    FediAccountBlock,
    FediFollower,
    FediFollowing,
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


def accounts_named(words, *, host=None, limit=3, counted=False) -> list[dict]:
    """Return the accounts whose handle or name holds these words.

    The one reading of accounts by name, whether the reader typed ``@paul`` or
    plain ``paul`` beside the titles: an exact handle first, then members of
    this server, then the accounts elsewhere this server already knows.
    Nothing is fetched — an account this server has never seen
    is for the ``@`` search to ask its server about.

    ``host`` keeps to one server, this one included; ``counted`` adds how many
    accounts a member follows and is followed by, which only this server can
    say. A member who chose not to be found (``fedi_discoverable``) is still
    found by their exact handle, as on Mastodon: whoever knows the address can
    reach them, nobody stumbles on them. An account elsewhere is shown as its
    page here already shows it to anyone, so never one suspended, on its own
    or with its server. Each is a dict of ``name``, ``handle``, ``url``,
    ``avatar_url`` and ``is_local``.
    """
    words = " ".join((words or "").split())
    if not words:
        return []
    here = urlparse(settings.ACTIVITYPUB_DOMAIN).hostname or ""
    host = (host or "").lower()
    found = []
    if not host or host == here:
        found += _members_named(words, here, limit=limit, counted=counted)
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


def _members_named(words, here, *, limit, counted) -> list[dict]:
    exact = Q(username__iexact=words)
    members = (
        get_user_model()
        .objects.filter(is_active=True)
        .exclude(userprofile__restriction__in=HIDDEN_RESTRICTIONS)
        .filter(_matching(words, handle="username", names="userprofile__display_name"))
        .filter(exact | Q(userprofile__fedi_discoverable=True))
        .select_related("userprofile")
        .order_by(_exact_first("username", words), "username")
    )
    if counted:
        suspended = blocked_accounts(FediAccountBlock.Severity.SUSPEND)
        members = members.annotate(
            followers=_accepted(FediFollower, suspended),
            following=_accepted(FediFollowing, suspended),
        )
    return [
        {
            "name": member.userprofile.name,
            "handle": f"@{member.username}@{here}" if here else f"@{member.username}",
            "url": reverse("user_profile_legacy", args=[member.username]),
            "avatar_url": member.userprofile.avatar_url or "",
            "is_local": True,
            "followers": getattr(member, "followers", None),
            "following": getattr(member, "following", None),
        }
        for member in members[:limit]
    ]


def _accepted(follows, suspended) -> Coalesce:
    """Count a member's accepted follows in ``follows``, suspended accounts left out.

    The figure the member's own page shows (:func:`fedi.selectors.follow_counts`).
    A subquery per row rather than two joins: joined together, a member's
    followers and following multiply each other before anything is counted.
    """
    counted = (
        follows.objects.filter(actor__user=OuterRef("pk"), state=follows.ACCEPTED)
        .exclude(remote_actor_id__in=suspended)
        .order_by()
        .values("actor")
        .annotate(n=Count("pk"))
        .values("n")
    )
    return Coalesce(Subquery(counted), 0)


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
            "name": actor.display_name or actor.username,
            "handle": f"@{actor.username}@{actor.host}",
            "url": remote_profile_url(actor.host, actor.username),
            "avatar_url": peer_link(actor.avatar_url),
            "is_local": False,
        }
        for actor in actors
    ]
