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
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from moviebuff.logs import log_evt

from ..audience import AS_PUBLIC
from ..models import FediAddressedInbox, FediFarewell, FediFollower, server_of
from ..utils import AP_CONTEXT, absolute_url, ap_actor, build_signed_headers
from .domains import is_suspended

# How long a farewell may go untouched before nothing is running for it any
# more. A retry chain that is alive comes back at most ``MAX_BACKOFF_S`` apart —
# thirty minutes, where the backoff is capped — so the threshold sits above it:
# below, a worker running a few minutes behind would be read as a dead one and
# the same inbox posted to twice.
STRANDED_AFTER = timedelta(minutes=35)

INBOX_MAX_LENGTH = FediAddressedInbox._meta.get_field("inbox").max_length


def remember_addressed(actor, target_inbox: str, document: dict) -> bool:
    """Note the server ``actor`` is about to post to at ``target_inbox``, for its farewell.

    The account's shared inbox stands in for it, the way a follower's does, so a
    server reached both ways is told once — but only one on the same server as
    ``target_inbox``. The document is the far side's to write, and a shared inbox
    anywhere else would let it choose where an erased member's farewell is sent.
    Noted before the post rather than after it: a farewell to an inbox that got
    nothing is harmless, a missing one is not.

    Returns ``False`` when the account is gone — erased while this send waited on
    the network. Nothing may go out in its name then: its farewell is written
    already, and this server is not in it.
    """
    endpoints = document.get("endpoints")
    shared = endpoints.get("sharedInbox") if isinstance(endpoints, dict) else None
    on_the_same_server = (
        isinstance(shared, str)
        and len(shared) <= INBOX_MAX_LENGTH
        and server_of(shared) != ""
        and server_of(shared) == server_of(target_inbox)
    )
    inbox = shared if on_the_same_server else target_inbox
    if len(inbox) > INBOX_MAX_LENGTH:
        log_evt("farewell.inbox_too_long", actor_id=actor.actor_id, length=len(inbox))
        return True
    try:
        FediAddressedInbox.objects.get_or_create(actor=actor, inbox=inbox)
    except IntegrityError:
        log_evt("farewell.account_gone_mid_send", actor_id=actor.actor_id, target_inbox_url=inbox)
        return False
    return True


def remember_reactor(actor, document: dict) -> None:
    """Note the server of an account that liked, boosted or answered a post of ``actor``'s.

    Its server fetched the post to show the reaction and keeps it, whether or
    not anybody there follows the member, so it is owed the farewell too — and
    the farewell cannot fetch anything at the erasure. ``document`` is the actor
    document the reaction's signature was checked against; an inbox it names on
    another server than the account's own is not taken.
    """
    inbox = document.get("inbox")
    owner = document.get("id")
    if not (isinstance(inbox, str) and isinstance(owner, str)):
        return
    if server_of(inbox) == "" or server_of(inbox) != server_of(owner):
        return
    remember_addressed(actor, inbox, document)


def inboxes_holding(actor) -> list[str]:
    """Every inbox known to hold something of this actor's, once each.

    Its followers', first: they are who the posts were delivered to. Those still
    waiting for an answer too — a member who approves their followers may leave
    requests unanswered, and the account they asked to follow is about to stop
    existing. A shared inbox stands in for everybody behind it, so a server with
    forty of this member's followers is told once rather than forty times.

    Then every inbox the member posted to directly, which may hold no follower
    at all: an answer to an account it named, a reaction told to a post's author,
    a follow, a block; and that of every account that liked, boosted or answered
    one of the member's posts. A blocked account is told too — its server holds the
    block, and drops it with the account. Only sends made since these inboxes
    were first remembered: an older one left no address to sign for.

    Never a server the moderators suspended: nothing is delivered there, and a
    farewell written for it would only be given up on, and logged as a server
    left believing the account is still there.
    """
    seen = []
    followers = actor.followers.filter(state__in=[FediFollower.ACCEPTED, FediFollower.PENDING])
    held = [follower.shared_inbox or follower.inbox for follower in followers]
    held += actor.addressed_inboxes.values_list("inbox", flat=True)
    for inbox in held:
        if inbox and inbox not in seen and not is_suspended(inbox):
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
