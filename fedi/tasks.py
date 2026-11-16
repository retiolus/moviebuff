import json
import random
import time
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Literal
from urllib.parse import urlparse

from celery import shared_task
from celery.exceptions import Retry
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.datastructures import CaseInsensitiveMapping

from moviebuff.logs import log_evt
from moviebuff.visibility import FOR_A_FOLLOWER
from notifications import services as notify
from users.models import get_or_create_profile

from .audience import carrying_addressing
from .cards import LIST
from .keys import remember_key
from .models import (
    FediActivity,
    FediActor,
    FediDelivery,
    FediFarewell,
    FediFollower,
    FediFollowing,
    FediInboxActivity,
    FediInstanceActor,
    FediReach,
    FediRemoteState,
    server_of,
)
from .services.blocks import kept_apart, lift_block, record_block
from .services.boosts import forget_boost, ingest_boost
from .services.domains import LIMIT, is_suspended, kept_away
from .services.farewell import pick_up_the_stranded, remember_addressed
from .services.mentions import speaks_to
from .services.notes import as_first_sight
from .services.peer_reactions import forget_reaction, record_reaction
from .services.profiles import (
    absorb_actor_update,
    forget_remote_actor,
    names_the_actor,
)
from .services.remote_list_reading import claim_due, claimed_until, read_remote_list
from .services.remote_lists import READ_TIME_LIMIT
from .services.remote_sync import (
    delivered_blind,
    forget_remote_object,
    holds_note,
    keep_mention,
    record_remote_activity,
    remember_actor,
)
from .services.replies import forget_reply, ingest_reply
from .services.reports import take_report
from .services.servers import delivery_paused, heard_from
from .services.spam import (
    drop_held,
    forget_old_held,
    held_for,
    hold,
    released,
    rows_of_the_note,
)
from .services.standings import absorb_removal
from .utils import (
    AP_CONTEXT,
    WITHDRAWALS,
    HttpSignatureError,
    ap_actor,
    fetch_actor,
    holds,
    inbox_for,
    is_actor_type,
    post_activity,
    post_as_it_was_signed,
    same_actor,
    same_host_path,
    save_activity,
    verify_http_signature,
)
from .utils_actor import canonicalize_local_actor

# Eight tries on a base of three spans a bit over an hour, which is what a peer
# needs to be restarted, upgraded or briefly unreachable without a post being
# lost. Five on a base of two spanned one minute.
MAX_RETRY = getattr(settings, "FEDI_MAX_RETRY", 8)
BACKOFF_BASE = getattr(settings, "FEDI_BACKOFF_BASE", 3)
JITTER_MIN = 0.8
JITTER_MAX = 1.2

# A Celery countdown is an ETA, and a Redis broker hands a message back to
# another worker once its visibility timeout passes — an hour, by default. Past
# that a retry stops being one delayed task and becomes two running tasks, so
# the wait is capped below it and anything longer is `manage.py redeliver`.
MAX_BACKOFF_S = 30 * 60

# Every task below is work another server can be handed twice without harm — an
# inbox keys on ap_id, an outbox walk upserts — and work that costs a post
# nobody ever receives if it is dropped. Acknowledged on the way out rather than
# on arrival, so a worker killed mid-task hands the message back to the broker
# instead of taking it to the grave: a deploy, a restart or a memory limit is
# enough, and the delivery that was in flight is the one nobody hears about.
KILLED_MEANS_UNDONE = {"acks_late": True, "reject_on_worker_lost": True}

# Well past what the bounded reads and the one delivery of a send can take: what
# is left to stop is a hang nothing here bounds. Unlike a lost worker, a task past
# its limit is acknowledged, so it does not come back to hold the next worker.
SEND_TIME_LIMIT = 5 * 60

# How long a farewell is worth retrying. It carries headers signed once, with a
# ``Date`` a peer checks and refuses when it is too far in the past, and there is
# no key left to sign fresh ones with — the account it belonged to is what the
# farewell is about. So this is not a policy about how hard to try, it is the
# shelf life of the only request that can ever be sent. An hour is a choice, not
# a number any specification gives: Mastodon allows twelve, others are stricter,
# and a peer stricter than an hour will have refused the farewell before this
# gives up on it anyway. It is where the backoff below runs out.
FAREWELL_WINDOW = timedelta(hours=1)


def _choose_target(f: FediFollower) -> str:
    return f.inbox or f.shared_inbox or ""


# What is still sent to an account that is not, or no longer, a follower.
ANSWERS_AND_WITHDRAWALS = frozenset({"Accept", "Reject", *WITHDRAWALS})


def _publishes(actor) -> bool:
    """Whether what ``actor``'s member does may leave this server at all."""
    return bool(settings.ACTIVITYPUB_ENABLED and get_or_create_profile(actor.user).fedi_enabled)


# What still reaches a member the moderators suspended: a request to follow
# them, to be turned away; whatever takes something back or answers a follow they
# sent, which keeps the follows standing through the suspension true; and a
# report, which is for the moderators.
HEARD_WHILE_SUSPENDED = frozenset({"Follow", "Accept", "Reject", "Block", "Flag", *WITHDRAWALS})


def heard_while_suspended(activity: dict) -> bool:
    """Whether an activity for a suspended member of ours is still taken in.

    An account elsewhere telling us its own profile changed is about that
    account, and is taken in whoever it was delivered to.
    """
    if activity.get("type") in HEARD_WHILE_SUSPENDED:
        return True
    obj = activity.get("object")
    return (
        activity.get("type") == "Update"
        and isinstance(obj, dict)
        and is_actor_type(obj.get("type"))
    )


# What still leaves for a member the moderators suspended: taking back what they
# sent, and turning away a request to follow them.
SENT_WHILE_SUSPENDED = frozenset({"Reject", *WITHDRAWALS})


def says_who_they_are(payload) -> bool:
    """Whether ``payload`` is an ``Update`` of an account's own document, not of a post."""
    if not isinstance(payload, dict):
        return False
    obj = payload.get("object")
    return payload.get("type") == "Update" and isinstance(obj, dict) and obj.get("type") == "Person"


def held_for_suspension(actor, payload) -> bool:
    """Whether ``payload`` stays here for its author's suspension, or for its lifting.

    Nothing of a suspended member's leaves but :data:`SENT_WHILE_SUSPENDED` and
    their account's document — and that only while it says what stands, so one
    marked ``suspended`` still queued once they are let go, or a profile edit
    queued before they were suspended, is not sent behind the right one.
    """
    suspended = is_suspended(actor.actor_id)
    if says_who_they_are(payload):
        return bool(payload["object"].get("suspended")) != suspended
    kind = payload.get("type") if isinstance(payload, dict) else ""
    return suspended and kind not in SENT_WHILE_SUSPENDED


def _calc_backoff(retry_count: int) -> int:
    base = BACKOFF_BASE**retry_count
    jitter = random.uniform(JITTER_MIN, JITTER_MAX)
    return max(1, min(MAX_BACKOFF_S, int(round(base * jitter))))


def _answered_follow(activity: dict, remote_actor_id: str, actor_url: str) -> dict:
    """Return the ``Follow`` to quote in the Accept or Reject that answers it.

    ActivityPub §7.5 lets the answer name the request by id alone, and Mastodon
    reads it that way, but Bookwyrm calls ``to_model()`` on whatever ``object``
    holds — a bare string has no such method, the Accept raises on their side,
    and the follower waits for ever on a request nobody ever settles. Quoting
    the whole activity is what Mastodon itself sends, so it is the one form
    every peer can read.
    """
    follow = {"type": "Follow", "actor": remote_actor_id, "object": actor_url}
    if follow_id := activity.get("id"):
        follow["id"] = follow_id
    return follow


def _follow_on_file(actor: FediActor, follower: FediFollower) -> str:
    """Return the id of the Follow ``follower`` sent ``actor``, read off the inbox.

    For a follower recorded before the id was kept on the row. Pleroma, Akkoma
    and Bookwyrm look an answer's Follow up by its id, and drop one without.
    """
    for body in (
        FediInboxActivity.objects.filter(actor=actor, body__contains=follower.remote_actor_id)
        .order_by("-created_at")
        .values_list("body", flat=True)[:50]
    ):
        try:
            activity = json.loads(body)
        except ValueError:
            continue
        if (
            isinstance(activity, dict)
            and activity.get("type") == "Follow"
            and same_actor(activity.get("actor"), follower.remote_actor_id)
            and isinstance(activity.get("id"), str)
        ):
            return activity["id"]
    return ""


def asks_first(actor: FediActor, follower: FediFollower) -> bool:
    """Whether ``actor``'s member is asked before ``follower`` follows them.

    A member who approves their followers is asked, unless this account already
    follows them: a Follow sent again is its server checking, and is answered as
    it was the first time. So is every member, by an account of a server the
    moderators limited.
    """
    return follower.state != FediFollower.ACCEPTED and (
        get_or_create_profile(actor.user).approves_followers
        or kept_away(follower.remote_actor_id) == LIMIT
    )


def answer_follow(
    actor: FediActor, follower: FediFollower, kind: Literal["Accept", "Reject"]
) -> None:
    """Send ``follower`` the ``Accept`` or ``Reject`` of the Follow it sent ``actor``.

    Addressed to that account alone, and quoting the Follow by the id it was
    sent under — kept on the row, since a member may answer days later.
    """
    if not follower.follow_ap_id:
        follower.follow_ap_id = _follow_on_file(actor, follower)
        if follower.follow_ap_id:
            follower.save(update_fields=["follow_ap_id"])
    activity = {"id": follower.follow_ap_id} if follower.follow_ap_id else {}
    answer = {
        "@context": AP_CONTEXT,
        "id": f"{actor.actor_id}/{kind.lower()}s/{uuid.uuid4()}",
        "type": kind,
        "actor": ap_actor(actor),
        "object": _answered_follow(activity, follower.remote_actor_id, actor.actor_id),
        "to": [follower.remote_actor_id],
    }
    record = save_activity(actor, kind, answer, visibility="direct")
    FediDelivery.objects.create(activity=record, follower=follower)
    transaction.on_commit(lambda: deliver_activity.delay(record.id, follower.id))


def start_reading(follower: FediFollower) -> None:
    """Hand a follower just accepted what was posted before they arrived.

    On the worker: the posts go out spaced apart, which no web request should
    wait through — accepting a whole list of requests at once least of all.
    """
    _queue(backfill_posts, follower.id)


def take_post(
    actor: FediActor, activity: dict, signed_actor: dict, *, released: bool = False
) -> dict:
    """Take in a post, an edit of one, or its deletion, from another server.

    The inbox runs this once a delivery is verified and not held, and a held one
    runs it when a moderator lets it through (``released``), with the actor
    document its signature was verified against then. Returns what the log says
    of it.
    """
    actor_url = actor.actor_id
    activity_type = activity.get("type", "")
    remote_actor_id = activity.get("actor")
    if isinstance(remote_actor_id, dict):
        remote_actor_id = remote_actor_id.get("id")
    obj = activity.get("object")
    obj_id = obj.get("id") if isinstance(obj, dict) else obj

    # An answer to one of our notes is addressed to us, whoever wrote
    # it, so it is taken before the question of who follows whom.
    answered = False
    if activity_type in ("Create", "Update") and isinstance(obj, dict):
        # A note let through may have been fetched along its thread while it
        # was held, and nobody was told then.
        tell = released and activity_type == "Create"
        answered = (
            ingest_reply(carrying_addressing(activity, obj), author=signed_actor, tell=tell)
            is not None
        )
    elif activity_type == "Delete":
        answered = forget_reply(obj_id or "", author_actor_id=remote_actor_id or "")
        # An answer takes its own lines down as it goes (see
        # ``forget_reply``). This is for the other thing a Delete can be
        # about here — a note that only named somebody — and it is
        # narrowed to what the sender themselves raised, because a
        # signature says who sent the Delete and nothing about what they
        # are entitled to take down.
        notify.forget_event(obj_id or "", by=remote_actor_id or "")
        notify.forget_post(obj_id or "", by=remote_actor_id or "")
        # The post itself goes whether or not anybody here still
        # follows its author: one read off an outbox, or kept while a
        # follow held, is still theirs to withdraw, and everything
        # this takes down is narrowed to what the sender wrote. An
        # answer is both a line in a thread and a post in the feed.
        forget_remote_object(remote_actor_id or "", obj_id or "")

    # A post is kept when somebody here follows its author. Anything more is
    # an open invitation to fill the database with strangers' posts.
    followed = (
        bool(remote_actor_id)
        and FediFollowing.objects.filter(
            remote_actor_id=remote_actor_id, state=FediFollowing.ACCEPTED
        ).exists()
    )
    taken = activity_type in ("Create", "Update") and not answered and isinstance(obj, dict)
    if followed and taken:
        record_remote_activity(remote_actor_id, activity)

    # Somebody talking to a member: they are told, and the note is kept as
    # Mastodon keeps it, though nobody here follows its author — see
    # fedi.services.mentions. Only once the member was told, so that a muted or
    # blocked account writes nothing; an edit of one already kept follows it.
    named = (
        taken
        and speaks_to(activity, obj, actor_url)
        and notify.mentioned(actor.user, notify.remote_brief(signed_actor), obj) is not None
    )
    if taken and not followed:
        if named:
            keep_mention(remote_actor_id, activity, signed_actor, addressed_to=actor_url)
        elif activity_type == "Update" and holds_note(remote_actor_id, obj_id):
            keep_mention(remote_actor_id, activity, signed_actor)
    return {
        "type": activity_type,
        "remote_actor_id": remote_actor_id,
        "followed": followed,
        "reply": answered,
        "mention": named,
    }


@shared_task(bind=True, max_retries=MAX_RETRY, **KILLED_MEANS_UNDONE)
def process_inbox_activity(self, inbox_activity_id):
    """Process an inbound ActivityPub message.

    ActivityPub §6.2.1 *Inbox* requires verifying HTTP signatures for
    authenticated deliveries (ActivityPub §7.1.1). The raw request is stored in
    :class:`~fedi.models.FediInboxActivity` and processed asynchronously.
    """

    log_evt("inbox.process.start", inbox_activity_id=inbox_activity_id)
    try:
        rec = FediInboxActivity.objects.select_related("actor", "actor__user").get(
            id=inbox_activity_id
        )
    except FediInboxActivity.DoesNotExist:
        log_evt("inbox.process.missing", inbox_activity_id=inbox_activity_id)
        return False
    if rec.status in (FediInboxActivity.HELD, FediInboxActivity.REJECTED) or released(rec):
        # Its moderator decides, or decided: a copy of this task the broker
        # handed back must not hold it again, nor take it in past them.
        log_evt("inbox.process.decided", inbox_activity_id=rec.id, status=rec.status)
        return True

    body_bytes = rec.body.encode()
    # HTTP header names are case-insensitive, and draft-cavage-12 lists the
    # signed ones in lower case. Storing them as JSON keeps whatever case the
    # sender used, so the lookup has to stay insensitive after the round trip.
    headers = CaseInsensitiveMapping(rec.headers or {})
    req = SimpleNamespace(
        method=rec.method,
        body=body_bytes,
        headers=headers,
        get_full_path=lambda: rec.path,
    )

    try:
        signed_actor, key_id = verify_http_signature(req, received_at=rec.created_at)
        log_evt("inbox.verify.ok", inbox_activity_id=rec.id, key_id=key_id)
        # It has just signed something, so it is theirs: what their server asks
        # for by GET later is checked against it, with nothing to fetch then.
        remember_key(
            key_id,
            signed_actor.get("id") or "",
            (signed_actor.get("publicKey") or {}).get("publicKeyPem") or "",
        )
        heard_from(key_id)
    except HttpSignatureError as exc:
        rec.status = FediInboxActivity.FAILED
        rec.last_error = str(exc)
        rec.save(update_fields=["status", "last_error"])
        log_evt("inbox.verify.failed", inbox_activity_id=rec.id, error=str(exc))
        return False

    try:
        activity = json.loads(rec.body)
    except Exception as exc:
        rec.status = FediInboxActivity.FAILED
        rec.last_error = f"invalid json: {exc}"
        rec.save(update_fields=["status", "last_error"])
        log_evt("inbox.activity.parse.error", inbox_activity_id=rec.id, error=str(exc))
        return False

    actor = rec.actor
    actor_url = actor.actor_id
    canonicalize_local_actor(actor, save=True)

    activity_type = activity.get("type", "")
    if activity_type in ("Create", "Update") and isinstance(activity, dict):
        # A post sent blind reaches its reader naming nobody; see fedi.audience.
        activity = delivered_blind(activity, actor_url)
    remote_actor_id = activity.get("actor")
    log_evt("inbox.activity.parsed", inbox_activity_id=rec.id, type=activity_type)
    if isinstance(remote_actor_id, dict):
        remote_actor_id = remote_actor_id.get("id")
    obj = activity.get("object")
    obj_id = obj.get("id") if isinstance(obj, dict) else obj

    # A valid signature proves who held the key, and nothing more. Every branch
    # below acts on the actor the *body* names, so without this the two can be
    # different people: anyone able to run an instance signs with their own key,
    # writes someone else's address in `actor`, and speaks in their name.
    signer_id = signed_actor.get("id") or key_id.split("#", 1)[0]
    if not same_actor(remote_actor_id, signer_id):
        rec.status = FediInboxActivity.FAILED
        rec.last_error = f"actor {remote_actor_id} is not the signer {signer_id}"
        rec.save(update_fields=["status", "last_error"])
        log_evt(
            "inbox.actor.mismatch",
            inbox_activity_id=rec.id,
            type=activity_type,
            actor=remote_actor_id,
            signer=signer_id,
        )
        return False

    # An account suspended on its own: its server is not, so its deliveries pass
    # the door whenever its key is not named after it, and are dropped here.
    if is_suspended(signer_id):
        rec.status = FediInboxActivity.PROCESSED
        rec.last_error = ""
        rec.save(update_fields=["status", "last_error"])
        log_evt("inbox.account.suspended", inbox_activity_id=rec.id, type=activity_type)
        return True

    # Nothing reaches a member of ours the moderators suspended: a request to
    # follow them is turned away below, the rest dropped here — save what takes
    # something back, settles a follow they already have, or is for the moderators.
    suspended_here = is_suspended(actor_url)
    if suspended_here and not heard_while_suspended(activity):
        rec.status = FediInboxActivity.PROCESSED
        rec.last_error = ""
        rec.save(update_fields=["status", "last_error"])
        log_evt("inbox.recipient.suspended", inbox_activity_id=rec.id, type=activity_type)
        return True

    try:
        if activity_type == "Accept":
            settled = 0
            if remote_actor_id:
                settled = FediFollowing.objects.filter(
                    actor=actor, remote_actor_id=remote_actor_id
                ).update(state=FediFollowing.ACCEPTED, last_error="")
            rec.status = FediInboxActivity.PROCESSED
            rec.last_error = ""
            rec.save(update_fields=["status", "last_error"])
            log_evt(
                "inbox.accept.processed",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
            )
            if settled:
                notify.follow_accepted(actor.user, notify.remote_brief(signed_actor))
                # Now that the follow holds, read what the account posted before
                # we asked. ActivityPub only delivers what comes next.
                _queue(sync_remote_actor_task, remote_actor_id)
            return True

        if activity_type == "Reject":
            # ActivityPub §7.1: the target refused. Drop the request so the
            # member is not left staring at a pending badge for ever.
            removed = 0
            if remote_actor_id:
                removed, _ = FediFollowing.objects.filter(
                    actor=actor, remote_actor_id=remote_actor_id
                ).delete()
            rec.status = FediInboxActivity.PROCESSED
            rec.last_error = ""
            rec.save(update_fields=["status", "last_error"])
            log_evt(
                "inbox.reject.processed",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
                removed=removed,
            )
            return True

        if activity_type == "Flag":
            # Another server's moderators passing on a report about one of ours.
            # Kept for ours to read, never answered.
            report = take_report(activity, remote_actor_id or "")
            rec.status = FediInboxActivity.PROCESSED
            rec.last_error = ""
            rec.save(update_fields=["status", "last_error"])
            log_evt(
                "inbox.flag.processed",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
                kept=report is not None,
            )
            return True

        if activity_type == "Block":
            # ActivityPub §7.5: the peer will carry nothing between the two
            # again. Never answered — a Block is a statement, not a request.
            record_block(actor, remote_actor_id or "")
            rec.status = FediInboxActivity.PROCESSED
            rec.last_error = ""
            rec.save(update_fields=["status", "last_error"])
            log_evt(
                "inbox.block.recorded",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
            )
            return True

        if activity_type == "Undo":
            # ActivityPub §7.12: an Undo of a Follow ends the subscription. The
            # object may be the embedded Follow or just its id.
            undone = obj if isinstance(obj, dict) else {}
            if undone.get("type") == "Follow" and remote_actor_id:
                FediFollower.objects.filter(actor=actor, remote_actor_id=remote_actor_id).delete()
                # A request withdrawn is no longer one to answer.
                notify.forget_request(actor.user, remote_actor_id)
                log_evt(
                    "inbox.undo.follow",
                    inbox_activity_id=rec.id,
                    remote_actor_id=remote_actor_id,
                )
            elif undone.get("type") == "Block" and remote_actor_id:
                # The block is lifted; the follows it severed do not come back.
                lift_block(actor, remote_actor_id)
                log_evt(
                    "inbox.undo.block",
                    inbox_activity_id=rec.id,
                    remote_actor_id=remote_actor_id,
                )
            elif forget_reaction(obj, remote_actor_id or "") or forget_boost(
                obj, remote_actor_id or ""
            ):
                # A like taken back leaves no line saying it was left.
                notify.forget_event(obj.get("id") if isinstance(obj, dict) else (obj_id or ""))
                log_evt(
                    "inbox.undo.reaction",
                    inbox_activity_id=rec.id,
                    remote_actor_id=remote_actor_id,
                )
            rec.status = FediInboxActivity.PROCESSED
            rec.last_error = ""
            rec.save(update_fields=["status", "last_error"])
            return True

        if activity_type in ("Like", "Announce"):
            # A reaction belongs to the note it names, whoever left it: somebody
            # who likes a post is not somebody this server follows.
            kept = record_reaction(activity, remote_actor_id or "", reactor=signed_actor)
            # No reaction was kept because the note is not ours. A boost is still
            # a post in its own right, and one from an account somebody here
            # follows is what they followed it for.
            boosted = None
            if not kept and activity_type == "Announce":
                boosted = ingest_boost(activity, remote_actor_id or "")
            if kept:
                notify.reacted(
                    activity_type,
                    obj_id or "",
                    notify.remote_brief(signed_actor),
                    ap_id=activity.get("id") or "",
                )
            rec.status = FediInboxActivity.PROCESSED
            rec.last_error = ""
            rec.save(update_fields=["status", "last_error"])
            log_evt(
                "inbox.reaction.processed",
                inbox_activity_id=rec.id,
                type=activity_type,
                remote_actor_id=remote_actor_id,
                object_id=obj_id,
                kept=kept,
                boosted=boosted is not None,
            )
            return True

        if activity_type == "Follow":
            inbox_url = shared_inbox = target_inbox_url = ""
            remote_actor = {}
            if remote_actor_id:
                try:
                    remote_actor = fetch_actor(remote_actor_id)
                except HttpSignatureError:
                    remote_actor = {}
                inbox_url = remote_actor.get("inbox") or ""
                shared_inbox = remote_actor.get("endpoints", {}).get("sharedInbox", "")
                target_inbox_url = inbox_url or shared_inbox
            if (
                suspended_here
                and actor.followers.filter(
                    remote_actor_id=remote_actor_id or "", state=FediFollower.ACCEPTED
                ).exists()
            ):
                # Its server checking a follow it has: kept through the suspension,
                # and left unanswered rather than turned into a refusal.
                rec.status = FediInboxActivity.PROCESSED
                rec.save(update_fields=["status"])
                log_evt("inbox.follow.kept", inbox_activity_id=rec.id)
                return True
            # A follow from an account our member blocked is refused the way any
            # other unanswerable one is: their server waits on the answer. So is
            # any new one while the moderators suspend our member.
            if (
                not obj_id
                or not same_host_path(obj_id, actor_url)
                or kept_apart(actor, remote_actor_id or "")
                or suspended_here
            ):
                # ActivityPub §7.5 Follow Activity: MUST send Reject when follow cannot be accepted
                if remote_actor_id and target_inbox_url:
                    follower, _ = FediFollower.objects.get_or_create(
                        actor=actor,
                        remote_actor_id=remote_actor_id,
                        defaults={
                            "inbox": target_inbox_url,
                            "shared_inbox": shared_inbox,
                            "state": FediFollower.BLOCKED,
                        },
                    )
                    if inbox_url:
                        follower.inbox = inbox_url
                    if shared_inbox:
                        follower.shared_inbox = shared_inbox
                    follower.follow_ap_id = activity.get("id") or ""
                    follower.state = FediFollower.BLOCKED
                    follower.save()
                    answer_follow(actor, follower, "Reject")
                rec.status = FediInboxActivity.PROCESSED
                rec.save(update_fields=["status"])
                log_evt(
                    "inbox.follow.rejected",
                    inbox_activity_id=rec.id,
                    remote_actor_id=remote_actor_id,
                )
                return True
            follower = None
            if remote_actor_id:
                follower, _ = FediFollower.objects.get_or_create(
                    actor=actor,
                    remote_actor_id=remote_actor_id,
                    defaults={
                        "inbox": target_inbox_url,
                        "shared_inbox": shared_inbox,
                    },
                )
                if inbox_url:
                    follower.inbox = inbox_url
                elif target_inbox_url:
                    follower.inbox = target_inbox_url
                if shared_inbox:
                    follower.shared_inbox = shared_inbox
                follower.follow_ap_id = activity.get("id") or ""
                follower.last_http_status = None
                follower.last_error = ""
                brief = notify.remote_brief(remote_actor or signed_actor)
                if remote_actor or signed_actor:
                    remember_actor(remote_actor_id, remote_actor or signed_actor)
                asked = asks_first(actor, follower)
                follower.state = FediFollower.PENDING if asked else FediFollower.ACCEPTED
                follower.save()
                if asked:
                    notify.follow_requested(actor.user, brief)
                else:
                    if target_inbox_url:
                        answer_follow(actor, follower, "Accept")
                        start_reading(follower)
                    notify.followed(actor.user, brief)

            rec.status = FediInboxActivity.PROCESSED
            rec.last_error = ""
            rec.save(update_fields=["status", "last_error"])
            log_evt(
                "inbox.follow.pending"
                if follower is not None and follower.state == FediFollower.PENDING
                else "inbox.follow.accepted",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
                follower_id=getattr(follower, "id", None),
            )
            return True

        # A peer whose profile moved sends the whole actor document back
        # (ActivityPub §6.3). It is not a post, and it used to fall through the
        # branch below and be dropped without a word — so a name or a picture
        # changed anywhere else stayed as it was here for ever.
        if activity_type == "Update" and names_the_actor(obj, remote_actor_id):
            moved = absorb_actor_update(remote_actor_id, obj)
            rec.status = FediInboxActivity.PROCESSED
            rec.last_error = ""
            rec.save(update_fields=["status", "last_error"])
            log_evt(
                "inbox.profile.updated",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
                moved=moved,
            )
            return True

        # An account that has been deleted, announced as a Delete naming the
        # person rather than anything they wrote.
        if activity_type == "Delete" and same_actor(obj_id, remote_actor_id):
            forget_remote_actor(remote_actor_id or "")
            rec.status = FediInboxActivity.PROCESSED
            rec.last_error = ""
            rec.save(update_fields=["status", "last_error"])
            log_evt(
                "inbox.profile.deleted",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
            )
            return True

        # A peer saying something has left one of their shelves. It touches no
        # note — theirs stay published, ours were never involved — so it is taken
        # before the post branch below rather than through it.
        if activity_type == "Remove":
            cleared = absorb_removal(remote_actor_id or "", activity)
            rec.status = FediInboxActivity.PROCESSED
            rec.last_error = ""
            rec.save(update_fields=["status", "last_error"])
            log_evt(
                "inbox.shelf.removed",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
                cleared=cleared,
            )
            return True

        if activity_type in ("Create", "Update", "Delete"):
            if activity_type == "Delete":
                drop_held(remote_actor_id or "", obj_id or "")
            elif isinstance(obj, dict):
                # Decided before anything of the note is stored or told: held,
                # it is nothing yet, and a moderator letting it through runs
                # what follows as if it had never been held.
                reasons = held_for(activity, obj, recipient=actor_url, sender=remote_actor_id or "")
                if reasons:
                    hold(rec, reasons, signed_actor, obj.get("id"))
                    log_evt(
                        "inbox.object.held",
                        inbox_activity_id=rec.id,
                        type=activity_type,
                        remote_actor_id=remote_actor_id,
                        reasons=",".join(reasons),
                    )
                    return True
            taken = take_post(actor, activity, signed_actor)
            rec.status = FediInboxActivity.PROCESSED
            rec.last_error = ""
            rec.save(update_fields=["status", "last_error"])
            log_evt("inbox.object.processed", inbox_activity_id=rec.id, **taken)
            return True

        # Unknown types are acknowledged without processing
        rec.status = FediInboxActivity.PROCESSED
        rec.last_error = ""
        rec.save(update_fields=["status", "last_error"])
        log_evt(
            "inbox.activity.unknown",
            inbox_activity_id=rec.id,
            type=activity_type,
        )
        return True

    except Exception as exc:  # pragma: no cover - unexpected errors
        rec.retry_count += 1
        rec.last_error = str(exc)
        if rec.retry_count >= MAX_RETRY:
            rec.status = FediInboxActivity.FAILED
            rec.save(update_fields=["status", "retry_count", "last_error"])
            log_evt("inbox.exception", inbox_activity_id=rec.id, error=str(exc))
            return False
        rec.save(update_fields=["retry_count", "last_error"])
        next_backoff_s = _calc_backoff(rec.retry_count)
        log_evt(
            "inbox.exception",
            inbox_activity_id=rec.id,
            error=str(exc),
            next_backoff_s=next_backoff_s,
        )
        raise self.retry(exc=exc, countdown=next_backoff_s) from exc


def _take_released(rec: FediInboxActivity) -> None:
    """Take in one delivery a moderator let through, as the inbox would have taken it.

    What the inbox would have dropped by now is dropped instead: the sender or
    the member it reached may have been suspended while it waited.
    """
    activity = json.loads(rec.body)
    sender = (rec.held_actor or {}).get("id") or ""
    actor = rec.actor
    kept_out = is_suspended(sender) or (
        is_suspended(actor.actor_id) and not heard_while_suspended(activity)
    )
    taken = {}
    if not kept_out:
        if activity.get("type") in ("Create", "Update"):
            activity = delivered_blind(activity, actor.actor_id)
        taken = take_post(actor, activity, rec.held_actor, released=True)
    rec.status = FediInboxActivity.PROCESSED
    rec.last_error = ""
    rec.save(update_fields=["status", "last_error", "updated_at"])
    log_evt("inbox.released.processed", inbox_activity_id=rec.id, kept_out=kept_out, **taken)


@shared_task(bind=True, max_retries=MAX_RETRY, **KILLED_MEANS_UNDONE)
def take_released(self, inbox_activity_id) -> bool:
    """Take in a held delivery a moderator released (``fedi.services.spam.release_held``).

    Any earlier delivery of the same note to the same member, released too and
    not taken in yet, goes first: an edit taken before the note it edits would
    be taken as the note, and the note then as an edit nobody is told about.
    Run twice, the second run finds nothing left to take.
    """
    try:
        with transaction.atomic():
            rec = (
                FediInboxActivity.objects.select_for_update(of=("self",))
                .select_related("actor", "actor__user")
                .filter(pk=inbox_activity_id)
                .first()
            )
            if rec is None or not released(rec):
                return False
            before = rows_of_the_note(
                rec.held_sender,
                rec.held_note_id,
                [FediInboxActivity.RECEIVED],
                actor=rec.actor,
                created_at__lte=rec.created_at,
            ).exclude(pk=rec.pk)
            for earlier in (
                FediInboxActivity.objects.select_for_update(of=("self",))
                .filter(pk__in=before.values("pk"))
                .select_related("actor", "actor__user")
                .order_by("created_at", "pk")
            ):
                if released(earlier):
                    _take_released(earlier)
            _take_released(rec)
        return True
    except Exception as exc:
        log_evt("inbox.released.exception", inbox_activity_id=inbox_activity_id, error=str(exc))
        raise self.retry(exc=exc, countdown=_calc_backoff(self.request.retries + 1)) from exc


@shared_task(**KILLED_MEANS_UNDONE)
def forget_held_mentions() -> int:
    """Delete the held and rejected deliveries older than the moderators keep them."""
    return forget_old_held()


@shared_task(bind=True, max_retries=MAX_RETRY, time_limit=SEND_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def deliver_activity(self, activity_id, follower_id, delivery_id=None, first_sight=False):
    """Deliver the activity to one follower, and write down how it went.

    ``delivery_id`` names the row this run is answering for, and the caller
    knows it: a fanout has just written it. The lookup below stays for a caller
    that does not — a task queued by an older version of this code, still in the
    broker across a deploy.

    There is now one row per activity and follower, and the database says so, so
    neither path can answer on the wrong one. They could: an edit fans its
    activity out again, and where every fanout left another row for the same
    pair, the result of each send went onto the first of the pile while the row
    the fanout had just written stayed ``queued`` for good. The post was
    delivered; the books said it never left.

    ``first_sight`` is not read: whether the follower's server holds the post
    decides the verb, for a catch-up as for an edit. It stays in the signature
    so that a send queued with it still runs.
    """
    log_evt("delivery.start", activity_id=activity_id, follower_id=follower_id)
    try:
        act = FediActivity.objects.select_related("actor", "actor__user").get(id=activity_id)
        fol = FediFollower.objects.get(id=follower_id)
        d = None
        if delivery_id is not None:
            d = FediDelivery.objects.filter(id=delivery_id, activity=act, follower=fol).first()
        if d is None:
            d, _ = FediDelivery.objects.get_or_create(activity=act, follower=fol)

        # The same rule the fanout keeps, kept again here because this is not
        # only reached from there: a retry left in the broker, and
        # `manage.py redeliver`, both arrive with a row and no idea what has
        # happened to the post since. A post taken back between the queueing and
        # the sending must not go out on the strength of a queue.
        if act.deleted_at and act.type not in WITHDRAWALS:
            d.status = FediDelivery.FAILED
            d.last_error = "Withdrawn before it was sent"
            d.save(update_fields=["status", "last_error"])
            log_evt("delivery.skip.withdrawn", follower_id=fol.id, activity_id=act.id)
            return False
        # The settings page promises that nothing leaves while the switch is
        # off, and a send queued before it was turned off, or by a catch-up,
        # would break that promise from the broker.
        if act.type not in ANSWERS_AND_WITHDRAWALS and not _publishes(act.actor):
            d.status = FediDelivery.FAILED
            d.last_error = "Federation is off for its author"
            d.save(update_fields=["status", "last_error"])
            log_evt("delivery.skip.federation_off", follower_id=fol.id, activity_id=act.id)
            return False
        if held_for_suspension(act.actor, act.payload):
            d.status = FediDelivery.FAILED
            d.last_error = "Its author is suspended"
            d.save(update_fields=["status", "last_error"])
            log_evt("delivery.skip.suspended", follower_id=fol.id, activity_id=act.id)
            return False
        # Likewise a follower the member removed, or never let in: what was
        # queued for them before goes nowhere. The answer to their Follow is
        # the one thing still owed them, and taking back what they already hold.
        if fol.state != FediFollower.ACCEPTED and act.type not in ANSWERS_AND_WITHDRAWALS:
            d.status = FediDelivery.FAILED
            d.last_error = "No longer a follower"
            d.save(update_fields=["status", "last_error"])
            log_evt("delivery.skip.not_a_follower", follower_id=fol.id, activity_id=act.id)
            return False

        target = _choose_target(fol)
        if not target:
            try:
                data = fetch_actor(fol.remote_actor_id)
                inbox = data.get("inbox") or ""
                shared = data.get("endpoints", {}).get("sharedInbox", "")
                if inbox:
                    fol.inbox = inbox
                if shared:
                    fol.shared_inbox = shared
                fol.save(update_fields=["inbox", "shared_inbox"])
                target = _choose_target(fol)
            except HttpSignatureError:
                target = ""

        if not target:
            d.status = FediDelivery.FAILED
            d.last_error = "No inbox/sharedInbox"
            d.save(update_fields=["status", "last_error"])
            log_evt("delivery.skip.no_target", follower_id=fol.id)
            return False

        canonicalize_local_actor(act.actor, save=False)
        if act.type == "Accept":
            log_evt(
                "accept.send.attempt",
                follower_id=fol.id,
                target_inbox_url=target,
                timeout_s=10,
            )
        else:
            log_evt(
                "delivery.attempt",
                follower_id=fol.id,
                target_inbox_url=target,
                timeout_s=10,
            )
        start = time.monotonic()
        # Read here, not at the fanout: a retry left in the broker sends the
        # post as it stands now, which may already be an edit, to a follower
        # who may still have no copy to apply it to.
        unseen = not holds(act, fol.remote_actor_id)
        payload = as_first_sight(act.payload) if unseen else act.payload
        resp = post_activity(act.actor, target, payload)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        ok = bool(resp and 200 <= resp.status_code < 300)
        d.last_http_status = getattr(resp, "status_code", None)
        if ok:
            d.status = FediDelivery.SENT
            d.last_error = ""
            fol.last_http_status = d.last_http_status
            fol.save(update_fields=["last_http_status"])
            d.save(update_fields=["status", "last_http_status", "last_error"])
            FediReach.objects.get_or_create(activity=act, server=server_of(fol.remote_actor_id))
            if act.type == "Accept":
                log_evt(
                    "accept.send.result",
                    follower_id=fol.id,
                    status=d.last_http_status,
                    ok=ok,
                    elapsed_ms=elapsed_ms,
                    error_type=None,
                    error_message="",
                )
            log_evt(
                "delivery.sent",
                follower_id=fol.id,
                status=d.last_http_status,
                target=target,
            )
            return True
        else:
            d.retry_count += 1
            d.status = FediDelivery.FAILED if d.retry_count >= MAX_RETRY else FediDelivery.QUEUED
            d.last_error = getattr(resp, "text", "")[:500] if resp is not None else "request failed"
            next_backoff_s = (
                _calc_backoff(d.retry_count) if d.status == FediDelivery.QUEUED else None
            )
            d.next_backoff_s = next_backoff_s
            d.save(
                update_fields=[
                    "status",
                    "retry_count",
                    "last_http_status",
                    "last_error",
                    "next_backoff_s",
                ]
            )
            if act.type == "Accept":
                log_evt(
                    "accept.send.result",
                    follower_id=fol.id,
                    status=d.last_http_status,
                    ok=ok,
                    elapsed_ms=elapsed_ms,
                    error_type=None,
                    error_message=d.last_error,
                )
            log_evt(
                "delivery.failed",
                follower_id=fol.id,
                status=d.last_http_status,
                retry=d.retry_count,
                error=d.last_error,
                next_backoff_s=next_backoff_s,
            )
            if d.status == FediDelivery.QUEUED:
                raise self.retry(countdown=next_backoff_s)
            return False
    except Retry:
        # `self.retry` signals by raising, and a `Retry` is an `Exception`. Left
        # to the handler below, every ordinary failed delivery was re-raised as a
        # surprise: logged as one, and rescheduled on a backoff counted from the
        # task's own attempts rather than the one just persisted on the row.
        raise
    except Exception as exc:  # pragma: no cover - unexpected errors
        next_backoff_s = _calc_backoff(self.request.retries + 1)
        log_evt("delivery.exception", error=str(exc), next_backoff_s=next_backoff_s)
        if self.request.retries < MAX_RETRY:
            raise self.retry(exc=exc, countdown=next_backoff_s) from exc
        return False


@shared_task(bind=True, max_retries=MAX_RETRY, time_limit=SEND_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def send_follow(self, following_id):
    """Deliver a recorded ``Follow`` to its target inbox (ActivityPub §7.1).

    The relationship row exists before this runs, so the member sees the request
    the moment they click; only the network call is retried here.
    """
    try:
        following = FediFollowing.objects.select_related("actor", "actor__user").get(
            id=following_id
        )
    except FediFollowing.DoesNotExist:
        # Cancelled before the worker picked it up.
        log_evt("follow.send.missing", following_id=following_id)
        return False

    if following.state != FediFollowing.PENDING:
        log_evt("follow.send.skip", following_id=following.id, state=following.state)
        return False

    target = following.remote_actor_id
    if is_suspended(target) or is_suspended(following.actor.actor_id):
        log_evt("follow.send.suspended", following_id=following.id)
        return False
    log_evt("follow.send.attempt", following_id=following.id, remote_actor=target)
    try:
        document = fetch_actor(target)
    except HttpSignatureError as exc:
        log_evt(
            "follow.send.unreachable",
            following_id=following.id,
            remote_actor=target,
            status=exc.status,
            error=str(exc),
        )
        if exc.status in (404, 410):
            # The server has been asked, and says there is nobody there
            # (RFC 9110 §15.5.5). Asking it another eight times over the next
            # few hours is not going to change its mind.
            return _fail_follow(following, FediFollowing.NO_SUCH_ACCOUNT)
        if exc.status is None:
            return _retry_follow(self, following, FediFollowing.SERVER_SILENT)
        return _retry_follow(self, following, FediFollowing.SERVER_REFUSED)

    remember_actor(target, document)
    target_inbox = inbox_for(document)
    if not target_inbox:
        return _fail_follow(following, FediFollowing.SERVER_REFUSED)
    if delivery_paused(target_inbox):
        # The fetch just above lifted a pause its failures earned; one that
        # stands was made by a moderator, and retrying will not lift it.
        return _fail_follow(following, FediFollowing.DELIVERY_STOPPED)
    if not remember_addressed(following.actor, target_inbox, document):
        return False

    payload = {
        "@context": AP_CONTEXT,
        "id": following.follow_ap_id,
        "type": "Follow",
        "actor": ap_actor(following.actor),
        "object": target,
    }
    resp = post_activity(following.actor, target_inbox, payload)
    status = getattr(resp, "status_code", None)
    if resp is not None and 200 <= status < 300:
        following.last_error = ""
        following.save(update_fields=["last_error", "updated_at"])
        log_evt("follow.send.sent", following_id=following.id, status=status)
        return True
    return _retry_follow(self, following, FediFollowing.SERVER_REFUSED, status=status)


def _retry_follow(task, following, trouble, *, status=None):
    """Record ``trouble`` on ``following`` and retry until the budget runs out."""
    if task.request.retries >= MAX_RETRY:
        return _fail_follow(following, trouble)
    following.last_error = trouble
    following.save(update_fields=["last_error", "updated_at"])
    countdown = _calc_backoff(task.request.retries + 1)
    log_evt(
        "follow.send.retry",
        following_id=following.id,
        error=trouble,
        status=status,
        next_backoff_s=countdown,
    )
    raise task.retry(countdown=countdown)


def _fail_follow(following, trouble):
    """Stop trying, leave the request pending, and say why it never left.

    The reason is stored marked as finished with, because the page tells a
    reader whether to wait or to try again themselves, and until now it told
    everyone to wait — including at the point where nothing was still running.
    """
    following.last_error = f"{FediFollowing.GAVE_UP}{trouble}"
    following.save(update_fields=["last_error", "updated_at"])
    log_evt("follow.send.failed", following_id=following.id, error=trouble)
    return False


@shared_task(bind=True, max_retries=MAX_RETRY, time_limit=SEND_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def send_undo_follow(self, actor_id, target_actor_id, follow_ap_id):
    """Deliver an ``Undo`` of a ``Follow`` (ActivityPub §6.10, §7.12).

    Takes plain values rather than a row id: the local relationship is dropped
    before this runs so the member never waits on the remote server.
    """
    try:
        actor = FediActor.objects.select_related("user").get(id=actor_id)
    except FediActor.DoesNotExist:
        return False

    log_evt("unfollow.send.attempt", actor_id=actor_id, remote_actor=target_actor_id)
    try:
        target_inbox = inbox_for(fetch_actor(target_actor_id))
    except HttpSignatureError as exc:
        if self.request.retries >= MAX_RETRY:
            log_evt("unfollow.send.failed", remote_actor=target_actor_id, error=str(exc))
            return False
        raise self.retry(exc=exc, countdown=_calc_backoff(self.request.retries + 1)) from exc

    if not target_inbox:
        return False

    payload = {
        "@context": AP_CONTEXT,
        "id": f"{actor.actor_id}/activities/{uuid.uuid4()}",
        "type": "Undo",
        "actor": ap_actor(actor),
        "object": {
            "id": follow_ap_id,
            "type": "Follow",
            "actor": ap_actor(actor),
            "object": target_actor_id,
        },
    }
    resp = post_activity(actor, target_inbox, payload)
    status = getattr(resp, "status_code", None)
    if resp is not None and 200 <= status < 300:
        log_evt("unfollow.send.sent", remote_actor=target_actor_id, status=status)
        return True
    if self.request.retries >= MAX_RETRY:
        log_evt("unfollow.send.failed", remote_actor=target_actor_id, status=status)
        return False
    raise self.retry(countdown=_calc_backoff(self.request.retries + 1))


@shared_task(bind=True, max_retries=MAX_RETRY, time_limit=SEND_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def send_to_actor(self, actor_id, target_actor_id, payload):
    """Deliver one activity to one account's inbox, retrying with backoff.

    What a Like, a boost and a reply all need and a follower fanout does not: a
    single recipient who is not a follower and has no :class:`FediFollower` row
    to read an inbox from, so the inbox is fetched from their actor document.
    With no ``actor_id`` it is sent as this server itself, for what no member
    should be named in: a report passed on.
    """
    if actor_id is None:
        actor = FediInstanceActor.current()
    else:
        try:
            actor = FediActor.objects.select_related("user").get(id=actor_id)
        except FediActor.DoesNotExist:
            return False

    kind = payload.get("type", "") if isinstance(payload, dict) else ""
    # Nothing a member does reaches a suspended account. A report passed on by
    # this server is for the moderators of the account's own server, and goes.
    if actor_id is not None and is_suspended(target_actor_id):
        log_evt("direct.send.suspended", ap_type=kind)
        return False
    if actor_id is not None and held_for_suspension(actor, payload):
        log_evt("direct.send.author_suspended", ap_type=kind)
        return False
    log_evt("direct.send.attempt", ap_type=kind, remote_actor=target_actor_id)
    try:
        document = fetch_actor(target_actor_id)
    except HttpSignatureError as exc:
        if self.request.retries >= MAX_RETRY:
            log_evt(
                "direct.send.failed",
                ap_type=kind,
                remote_actor=target_actor_id,
                error=str(exc),
            )
            return False
        raise self.retry(exc=exc, countdown=_calc_backoff(self.request.retries + 1)) from exc

    target_inbox = inbox_for(document)
    if not target_inbox:
        log_evt(
            "direct.send.failed",
            ap_type=kind,
            remote_actor=target_actor_id,
            error="no inbox",
        )
        return False

    if actor_id is not None and not remember_addressed(actor, target_inbox, document):
        return False
    resp = post_activity(actor, target_inbox, payload)
    status = getattr(resp, "status_code", None)
    if resp is not None and 200 <= status < 300:
        log_evt("direct.send.sent", ap_type=kind, remote_actor=target_actor_id, status=status)
        return True
    if self.request.retries >= MAX_RETRY:
        log_evt("direct.send.failed", ap_type=kind, remote_actor=target_actor_id, status=status)
        return False
    raise self.retry(countdown=_calc_backoff(self.request.retries + 1))


@shared_task
def report_passed_on(delivered, report_pk):
    """Write on a report whether the server it was sent on to took it.

    Called with what :func:`send_to_actor` returned, once it has stopped trying.
    """
    from fedi.services.reports import record_passed_on

    record_passed_on(report_pk, delivered=bool(delivered))


@shared_task
def report_not_passed_on(request, exc, traceback, report_pk):
    """Write on a report that its delivery failed: what Celery calls when the task raised."""
    from fedi.services.reports import record_passed_on

    record_passed_on(report_pk, delivered=False)


@shared_task(**KILLED_MEANS_UNDONE)
def purge_suspended_domain(domain):
    """Forget what a suspended domain left here, out of band: it may be a great deal."""
    from fedi.services.domains import purge_domain

    return purge_domain(domain)


# How many stretches of one account's outbox a single visit may set off. At the
# stretch the sync reads this is far more history than any real account has; it
# is here so that an outbox paging without end costs a bounded amount of work.
MAX_SYNC_CHAIN = 25
# What one task reading a peer may hold its worker for, past every read's own
# bound: a server answering each page just inside it would otherwise hold one for
# half an hour a stretch.
OUTBOX_STRETCH_TIME_LIMIT = 10 * 60
POST_READ_TIME_LIMIT = 5 * 60


@shared_task(bind=True, max_retries=2, time_limit=OUTBOX_STRETCH_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def sync_remote_actor_task(self, actor_id, depth=0):
    """Refresh a remote actor and backfill its outbox out of band.

    An account's history is read a stretch at a time, and the task asks for the
    next stretch itself rather than waiting for somebody to open the profile
    again — otherwise a list of several hundred titles would need as many visits
    as it has stretches before it was all here.
    """
    from fedi.services.remote_sync import sync_remote_actor

    result = sync_remote_actor(actor_id)
    if result.get("more") and depth < MAX_SYNC_CHAIN:
        if "retry_in" in result:
            _queue_after(result["retry_in"], sync_remote_actor_task, actor_id, depth + 1)
        else:
            _queue(sync_remote_actor_task, actor_id, depth + 1)
    return result


# What one sweep may re-read. A page marks everything it draws as due, and the
# sweep is the only thing that ever asks about any of it again, so the ceiling
# belongs here rather than on the page: a note with hundreds of answers costs a
# bounded amount of other servers' bandwidth however often it is opened.
REFRESH_SWEEP_LIMIT = getattr(settings, "FEDI_REFRESH_SWEEP_LIMIT", 50)
# A backstop under a sweep that every read already bounds (half a minute each,
# see fedi.services.refresher._http_get_ap): no peer holds a worker past it.
REFRESH_TIME_LIMIT = 30 * 60


@shared_task(bind=True, max_retries=2, time_limit=REFRESH_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def refresh_due_remotes(self, limit: int = REFRESH_SWEEP_LIMIT):
    """Read again the remote things that have fallen due.

    Every page showing somebody else's words marks them due as it draws them
    (:mod:`fedi.swr`), which on its own only writes down that they are worth
    asking about again. This is what asks. Without it a reply is fetched once
    and never looked at afterwards, and a peer that says nothing has the last
    word: an answer its author has taken down stays on the page for good,
    because a ``Delete`` is a delivery like any other and a delivery that never
    arrives is never missed.
    """
    from fedi.services.refresher import refresh_remote_batch

    return refresh_remote_batch(limit=limit)


@shared_task(bind=True, max_retries=2, time_limit=REFRESH_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def refresh_remote_states(self, state_ids):
    """Read again exactly the remote rows somebody asked about.

    The sweep reads whatever has been due longest, so a row pressed for by
    hand could sit behind a backlog of others; this reads the ones named. Those
    their host's budget turns away are asked for again once it has room, since
    nothing else would come back for them before some page set off a sweep.
    """
    from fedi.services.refresher import refresh_states

    states = list(FediRemoteState.objects.filter(pk__in=state_ids).order_by("pk"))
    result = refresh_states(states)
    if result["throttled_ids"]:
        try:
            refresh_remote_states.apply_async(
                args=[result["throttled_ids"]], countdown=result["retry_in"]
            )
        except Exception as exc:  # pragma: no cover - broker outage
            log_evt("task.enqueue.failed", task=refresh_remote_states.name, error=str(exc))
    return result


@shared_task(
    bind=True, max_retries=MAX_RETRY, time_limit=POST_READ_TIME_LIMIT, **KILLED_MEANS_UNDONE
)
def file_held_entry_task(self, remote_actor_id, note_id):
    """File a peer's entry that arrived while nobody could answer for its title.

    Tried again with a delivery's backoff, a little over an hour in all: an
    outage longer than that leaves the entry to its next edit, or to
    ``backfill_remote_reviews --fetch``.
    """
    from fedi.services.movies import TITLE_UNANSWERED
    from fedi.services.remote_sync import file_held_entry, held_entry_settled

    try:
        filed = file_held_entry(remote_actor_id, note_id)
    except TITLE_UNANSWERED as exc:
        if self.request.retries < MAX_RETRY:
            raise self.retry(exc=exc, countdown=_calc_backoff(self.request.retries + 1)) from exc
        log_evt("remote.entry.unfiled", remote_actor=remote_actor_id, note_id=note_id)
        filed = False
    held_entry_settled(remote_actor_id, note_id)
    return filed


@shared_task(bind=True, max_retries=2, time_limit=POST_READ_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def fetch_answered_note_task(self, note_id, height=1, named_from=""):
    """Fetch the post a reply answers, so the reply can be read as one.

    A reply reaches this server whole and the post it hangs from does not — the
    two are on different servers as often as not, and following an account is
    not following everybody they talk to. Without this the card above the reply
    can only say which server the conversation is on; with it, it names the post
    and links to a page here. ``height`` and ``named_from`` default for a task queued
    before they existed; how far up it goes is
    :func:`fedi.answers.absorb_answered_note`'s.
    """
    from fedi.answers import absorb_answered_note

    return absorb_answered_note(note_id, height, named_from)


@shared_task(bind=True, max_retries=2, time_limit=POST_READ_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def fetch_thread_task(self, note_id):
    """Read the conversation under a peer's post, out of band.

    Asked for by the page that draws the post, which then renders what this
    server already holds rather than waiting on the one that holds the rest.
    See :mod:`fedi.services.threads` for what bounds the walk.
    """
    from fedi.services.threads import absorb_thread, thread_walked

    try:
        return absorb_thread(note_id)
    finally:
        thread_walked(note_id)


def queue_with_backoff(task, *args) -> None:
    """Run ``task`` once the first retry's wait has passed, as a retry would."""
    _queue_after(_calc_backoff(1), task, *args)


def _queue_after(seconds: int, task, *args) -> None:
    """Run ``task`` through the broker in ``seconds``."""
    try:
        task.apply_async(args=args, countdown=seconds)
    except Exception as exc:  # pragma: no cover - broker outage
        log_evt("task.enqueue.failed", task=task.name, error=str(exc))


def _queue(task, *args) -> bool:
    """Run ``task`` through the broker, or inline when there is none.

    Answers whether it was handed over, for a caller with somebody to tell.
    """
    try:
        task.delay(*args)
    except Exception as exc:  # pragma: no cover - broker outage
        log_evt("task.enqueue.failed", task=task.name, error=str(exc))
        return False
    return True


def deliver_activity_locally(activity_id, follower_id):
    """Record a delivery for a local follower without HTTP."""
    try:
        act = FediActivity.objects.get(id=activity_id)
        fol = FediFollower.objects.get(id=follower_id)
    except Exception:
        return False
    log_evt("delivery.local", follower_id=fol.id, ap_id=act.ap_id)
    return True


# A list's post is dated by the list, and only a server holding a copy keeps its
# edits: one made in March is not among a November follower's newest posts, and
# without this every later change to it would be dropped there.
LISTS_IN_CATCH_UP = 50
CATCH_UP_SPACING_S = 0.2


@shared_task(**KILLED_MEANS_UNDONE)
def backfill_posts(follower_id, limit: int = 20, max_age_days: int = 90) -> int:
    """Push the most recent activities, then every list, to a newly accepted follower.

    Parameters
    ----------
    follower_id: int
        Identifier of the :class:`FediFollower`.
    limit: int, optional
        Maximum number of activities to deliver. Defaults to ``20``.
    max_age_days: int, optional
        Only activities newer than this many days are considered. ``None``
        disables the age check. Lists are sent whatever their age, up to
        ``LISTS_IN_CATCH_UP`` of them, most recently changed first.

    Returns
    -------
    int
        Number of activities delivered.
    """
    try:
        fol = FediFollower.objects.select_related("actor").get(id=follower_id)
    except FediFollower.DoesNotExist:
        return 0

    if (
        fol.state != FediFollower.ACCEPTED
        or not _publishes(fol.actor)
        or is_suspended(fol.actor.actor_id)
    ):
        return 0

    # An edit rewrites a note's activity in place, so an entry that has been
    # touched since it was first published is stored as an ``Update`` for good.
    # Filtering on ``Create`` alone therefore hid exactly the entries a member is
    # keeping up — every season of a series watched episode by episode — from
    # every follower who arrived after the first tick. They go out under
    # ``Create`` to a server that never had them, see ``as_first_sight``, and
    # as the ``Update`` they are to one that has: a returning follower's server
    # applies no other verb to the copy it kept while they were away.
    standing = FediActivity.objects.filter(
        actor=fol.actor,
        type__in=("Create", "Update"),
        payload__object__type="Note",
        # Never what was for the accounts it names: they were sent it when it was written.
        visibility__in=FOR_A_FOLLOWER,
        deleted_at__isnull=True,
    )
    qs = standing.order_by("-created_at")

    if max_age_days is not None:
        cutoff = timezone.now() - timedelta(days=max_age_days)
        qs = qs.filter(created_at__gte=cutoff)

    newest = list(qs[:limit])
    lists = (
        standing.filter(action=LIST)
        .exclude(id__in=[act.id for act in newest])
        .order_by("-updated_at", "-id")[:LISTS_IN_CATCH_UP]
    )
    activities = [*reversed(newest), *lists]
    delivered = 0
    log_evt("backfill.start", follower_id=fol.id, activities=len(activities))
    local = urlparse(fol.remote_actor_id).hostname == urlparse(settings.ACTIVITYPUB_DOMAIN).hostname
    for position, act in enumerate(activities):
        if local:
            deliver_activity_locally(act.id, fol.id)
        else:
            # Spaced in the broker, so they still arrive oldest first, rather
            # than by sleeping here: seventy sends would hold a worker that
            # inbox processing shares for fourteen seconds.
            deliver_activity.apply_async(
                args=(act.id, fol.id), countdown=position * CATCH_UP_SPACING_S
            )
        delivered += 1
    log_evt("backfill.done", follower_id=fol.id, delivered=delivered)
    return delivered


@shared_task(bind=True, max_retries=MAX_RETRY, time_limit=SEND_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def deliver_farewell(self, farewell_id):
    """Post one ``Delete`` of an actor to one inbox, after the account has gone.

    Nothing here may rebuild the request: see
    :class:`~fedi.models.FediFarewell`. What is left to decide is whether it
    landed, and whether it is still worth another try.
    """
    farewell = FediFarewell.objects.filter(id=farewell_id, sent_at__isnull=True).first()
    if farewell is None:
        # Already delivered, or the operator cleared it. Either way there is
        # nothing left to say to this inbox.
        return False

    inbox = farewell.inbox
    log_evt("farewell.attempt", farewell_id=farewell.id, target_inbox_url=inbox)
    resp = post_as_it_was_signed(inbox, farewell.body.encode(), farewell.headers)
    farewell.attempts += 1
    status = getattr(resp, "status_code", None)
    if resp is not None and 200 <= resp.status_code < 300:
        # Said, so it goes: the row names the member who asked to stop existing
        # here, and the log line is what a server was told about.
        farewell.delete()
        log_evt("farewell.sent", farewell_id=farewell_id, target_inbox_url=inbox, status=status)
        return True

    farewell.last_http_status = status
    farewell.last_error = getattr(resp, "text", "")[:500] if resp is not None else "request failed"
    farewell.last_attempt_at = timezone.now()
    farewell.save(update_fields=["attempts", "last_attempt_at", "last_http_status", "last_error"])
    if timezone.now() - farewell.created_at >= FAREWELL_WINDOW:
        # Nothing would be accepted past the window, and nothing here can sign a
        # fresh request. The row goes for the same reason as above — what is left
        # of it is this line, saying which server still believes the account is
        # there.
        attempts = farewell.attempts
        farewell.delete()
        log_evt(
            "farewell.gave_up",
            farewell_id=farewell_id,
            target_inbox_url=inbox,
            attempts=attempts,
        )
        return False
    raise self.retry(countdown=_calc_backoff(farewell.attempts))


@shared_task(**KILLED_MEANS_UNDONE)
def sweep_farewells():
    """Take back the farewells no worker is holding any more.

    On a timer rather than on a trigger, because what it repairs is a task that
    was lost: nothing the loss could have taken with it may be what starts this.
    """
    return pick_up_the_stranded()


@shared_task(**KILLED_MEANS_UNDONE)
def read_peer_lists() -> int:
    """Queue a read of each peer's list whose titles are owed, and say how many.

    On a timer, never from the inbox: what is owed is a column of the list
    (see :mod:`fedi.services.remote_list_reading`), so a read the broker lost is
    queued again once its hold runs out.
    """
    now = timezone.now()
    claimed = claim_due(now=now)
    for remote_list_id in claimed:
        _queue(read_remote_list_task, remote_list_id, claimed_until(now).isoformat())
    return len(claimed)


@shared_task(time_limit=READ_TIME_LIMIT.total_seconds(), **KILLED_MEANS_UNDONE)
def read_remote_list_task(remote_list_id, claim=None):
    """Read one peer's list: walk its pages if they are owed, then look its titles up.

    ``claim`` is the stamp of the sweep's claim, absent from a read queued before
    it was passed.
    """
    return read_remote_list(
        remote_list_id,
        now=timezone.now(),
        claim=datetime.fromisoformat(claim) if claim else None,
    ).outcome
