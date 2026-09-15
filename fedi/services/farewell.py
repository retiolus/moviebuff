"""The one thing a server says on its own behalf when a member is erased.

Every other activity here is about something a member did. This one is about
them no longer existing, and it is the only activity that has to be written
before the rows it is made of are destroyed — see
:class:`fedi.models.FediFarewell` for why it cannot travel the ordinary way.
"""

import json
import uuid

from django.conf import settings
from django.db import transaction
from django.urls import reverse

from moviebuff.logs import log_evt

from ..models import FediFarewell, FediFollower
from ..utils import AP_CONTEXT, AS_PUBLIC, absolute_url, ap_actor, build_signed_headers


def inboxes_holding(actor) -> list[str]:
    """Every inbox that has been handed something this actor published, once each.

    Only the followers: they are who the posts were delivered to, and the only
    peers this server knows an inbox for without going and asking. A shared
    inbox stands in for everybody behind it, so a server with forty of this
    member's followers is told once rather than forty times.

    Not the accounts the member followed — ``FediFollowing`` keeps an actor
    address and no inbox, and resolving forty of them would mean forty fetches
    at the exact moment the account is being destroyed.
    """
    seen = []
    for follower in actor.followers.filter(state=FediFollower.ACCEPTED):
        inbox = follower.shared_inbox or follower.inbox
        if inbox and inbox not in seen:
            seen.append(inbox)
    return seen


def say_goodbye(user) -> int:
    """Write and sign the ``Delete`` of ``user``'s actor, and return how many were written.

    Called while the account still exists — the key it signs with is about to be
    destroyed. Delivery happens afterwards, out of band, from what this leaves
    behind.
    """
    actor = getattr(user, "fediactor", None)
    if not actor or not settings.ACTIVITYPUB_ENABLED:
        return 0
    inboxes = inboxes_holding(actor)
    if not inboxes:
        return 0

    # Read as bytes once and stored as written: the digest in every set of
    # headers below is of these exact bytes, so nothing may re-serialize them.
    payload = {
        "@context": AP_CONTEXT,
        "id": absolute_url(reverse("activity", args=[uuid.uuid4()])),
        "type": "Delete",
        "actor": ap_actor(actor),
        "object": ap_actor(actor),
        "to": [AS_PUBLIC],
    }
    body = json.dumps(payload).encode()

    written = 0
    for inbox in inboxes:
        headers, _ = build_signed_headers(actor, inbox, body)
        _, created = FediFarewell.objects.get_or_create(
            actor_id=actor.actor_id,
            inbox=inbox,
            defaults={"body": body.decode(), "headers": headers},
        )
        written += int(created)
    log_evt("farewell.written", actor_id=actor.actor_id, inboxes=written)
    return written


def deliver_when_the_account_is_gone(actor_id: str) -> None:
    """Queue the farewells for ``actor_id`` once the deletion has committed.

    After the commit, deliberately: before it, the account is still there to be
    read, and a peer that acted on the ``Delete`` quickly enough would find it.
    """

    def queue():
        from ..tasks import deliver_farewell

        for farewell in FediFarewell.objects.filter(actor_id=actor_id, sent_at__isnull=True):
            deliver_farewell.delay(farewell.id)

    transaction.on_commit(queue)
