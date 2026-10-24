"""The one thing a server says on its own behalf when a member is erased.

Every other activity here is about something a member did. This one is about
them no longer existing, and it is the only activity that has to be written
before the rows it is made of are destroyed — see
:class:`fedi.models.FediFarewell` for why it cannot travel the ordinary way.
"""

import json
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from moviebuff.logs import log_evt

from ..audience import AS_PUBLIC
from ..models import FediFarewell, FediFollower
from ..utils import AP_CONTEXT, absolute_url, ap_actor, build_signed_headers

# How long a farewell may go untouched before nothing is running for it any
# more. A retry chain that is alive comes back at most ``MAX_BACKOFF_S`` apart —
# thirty minutes, where the backoff is capped — so the threshold sits above it:
# below, a worker running a few minutes behind would be read as a dead one and
# the same inbox posted to twice.
STRANDED_AFTER = timedelta(minutes=35)


def inboxes_holding(actor) -> list[str]:
    """Every follower's inbox, once each: where this actor's posts were delivered.

    Only the followers: they are who the posts were delivered to, and the only
    peers this server knows an inbox for without going and asking. An answer
    sent to an account it named that does not follow the member is not reached
    this way, and stays on that account's server. Those still
    waiting for an answer too — a member who approves their followers may leave
    requests unanswered, and the account they asked to follow is about to stop
    existing. A shared inbox stands in for everybody behind it, so a server with
    forty of this member's followers is told once rather than forty times.

    Not the accounts the member followed — ``FediFollowing`` keeps an actor
    address and no inbox, and resolving forty of them would mean forty fetches
    at the exact moment the account is being destroyed.
    """
    seen = []
    for follower in actor.followers.filter(state__in=[FediFollower.ACCEPTED, FediFollower.PENDING]):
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


def stranded(now=None):
    """The farewells nobody is holding any more, oldest first.

    Pending and untouched for longer than a live retry chain ever goes quiet.
    A row still being retried is not in here, and that is the whole point of the
    threshold: the sweep must not post to an inbox a worker is already posting to.
    """
    now = now or timezone.now()
    idle_since = now - STRANDED_AFTER
    return (
        FediFarewell.objects.filter(sent_at__isnull=True)
        .filter(
            Q(last_attempt_at__isnull=True, created_at__lt=idle_since)
            | Q(last_attempt_at__lt=idle_since)
        )
        .order_by("created_at", "pk")
    )


def _claimed(farewell, now) -> bool:
    """Take the row, or leave it to whoever took it first.

    Two sweeps can overlap — a timer and an operator, or two ticks over a slow
    one — and both would otherwise hand the same farewell to a worker. The stamp
    they compete for is the one they are about to write, so exactly one wins.
    """
    return bool(
        FediFarewell.objects.filter(
            pk=farewell.pk, last_attempt_at=farewell.last_attempt_at
        ).update(last_attempt_at=now)
    )


def pick_up_the_stranded() -> dict:
    """Come back for the farewells whose delivery task never ran, and clear the rest.

    A farewell travels on one Celery retry chain and on nothing else: the row
    carries no schedule of its own. A broker that drops the message, or a worker
    killed between two retries, therefore strands it — pending for ever, saying
    nothing to the server it was written for, and still holding the address of
    somebody who asked to stop existing here.

    What to do about one depends only on the clock. Inside the window the
    request is still a request a peer will take, so the row is handed to a worker
    again. Past it there is nothing left to send and nothing here that could sign
    a fresh one, so the row goes the same way
    :func:`fedi.tasks.deliver_farewell` retires one: the log line survives, the
    row does not.
    """
    from ..tasks import FAREWELL_WINDOW, deliver_farewell

    now = timezone.now()
    picked_up = given_up = 0
    for farewell in stranded(now):
        if not _claimed(farewell, now):
            continue
        if now - farewell.created_at >= FAREWELL_WINDOW:
            # Read off the row first: deleting it clears the primary key, and
            # this line is the only thing left saying which server was never told.
            farewell_id, inbox, attempts = farewell.id, farewell.inbox, farewell.attempts
            farewell.delete()
            log_evt(
                "farewell.gave_up",
                farewell_id=farewell_id,
                target_inbox_url=inbox,
                attempts=attempts,
                stranded=True,
            )
            given_up += 1
            continue
        deliver_farewell.delay(farewell.id)
        log_evt(
            "farewell.picked_up",
            farewell_id=farewell.id,
            target_inbox_url=farewell.inbox,
            attempts=farewell.attempts,
        )
        picked_up += 1
    return {"picked_up": picked_up, "given_up": given_up}
