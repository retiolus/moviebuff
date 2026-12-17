import hashlib
import json
import random
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Literal
from urllib.parse import urlparse

from celery import shared_task
from celery.exceptions import Retry
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F, QuerySet
from django.http import Http404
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
    FediRemoteActor,
    FediRemoteState,
    server_of,
)
from .services.blocks import kept_apart, lift_block, record_block
from .services.boosts import forget_boost, ingest_boost
from .services.domains import LIMIT, is_suspended, kept_away
from .services.farewell import pick_up_the_stranded, remember_addressed
from .services.markup import LEARN_AGAIN_AFTER, LEARNED_MAX
from .services.mentions import speaks_to
from .services.note_collections import served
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
from .services.servers import delivery_paused, heard_from, heard_from_before, refused_for_good
from .services.spam import (
    drop_held,
    forget_old_held,
    held_address,
    held_for,
    hold,
    released,
    rows_of_the_note,
)
from .services.standings import absorb_removal
from .services.webfinger import discover_actor
from .utils import (
    AP_CONTEXT,
    WITHDRAWALS,
    HttpSignatureError,
    ap_actor,
    fetch_actor,
    holds,
    inbox_for,
    is_actor_type,
    may_deliver,
    parse_signature_header,
    post_activity,
    post_as_it_was_signed,
    same_actor,
    same_host_path,
    save_activity,
    signing_actor,
    undo_id,
    verify_http_signature,
)
from .utils_actor import canonicalize_local_actor

# Eight tries on a base of three span a bit over an hour: a peer can restart or upgrade without a
# post lost.
MAX_RETRY = getattr(settings, "FEDI_MAX_RETRY", 8)
BACKOFF_BASE = getattr(settings, "FEDI_BACKOFF_BASE", 3)
JITTER_MIN = 0.8
JITTER_MAX = 1.2

# A Redis broker hands a message back after its visibility timeout (an hour): a longer retry would
# run twice, so the wait is capped below it and anything longer is `manage.py redeliver`.
MAX_BACKOFF_S = 30 * 60

# Work another server can be handed twice without harm, acknowledged late: a worker killed mid-task
# hands the message back, so an in-flight delivery is not lost.
KILLED_MEANS_UNDONE = {"acks_late": True, "reject_on_worker_lost": True}

# Past what bounded reads and one delivery take: what is left is a hang. A task past it is
# acknowledged, not redelivered.
SEND_TIME_LIMIT = 5 * 60

# Shelf life of a farewell: peers check the ``Date`` and no key is left to re-sign it.
FAREWELL_WINDOW = timedelta(hours=1)


def _choose_target(f: FediFollower) -> str:
    return f.inbox or f.shared_inbox or ""


ANSWERS_AND_WITHDRAWALS = frozenset({"Accept", "Reject", *WITHDRAWALS})

# What an Undo names by its own id (ActivityPub §6.10).
TAKEN_BACK_BY_UNDO = frozenset({"Follow", "Like", "Announce", "Block"})


# What still reaches a suspended member: a follow request (turned away), what takes something back
# or answers a follow they sent, and a report.
HEARD_WHILE_SUSPENDED = frozenset({"Follow", "Accept", "Reject", "Block", "Flag", *WITHDRAWALS})


def heard_while_suspended(activity: dict) -> bool:
    """Whether an activity for a suspended member of ours is still taken in.

    An account's own profile ``Update`` is taken in whoever it was delivered to.
    """
    if activity.get("type") in HEARD_WHILE_SUSPENDED:
        return True
    obj = activity.get("object")
    return (
        activity.get("type") == "Update"
        and isinstance(obj, dict)
        and is_actor_type(obj.get("type"))
    )


SENT_WHILE_SUSPENDED = frozenset({"Reject", *WITHDRAWALS})


def says_who_they_are(payload) -> bool:
    """Whether ``payload`` is an ``Update`` of an account's own document, not of a post."""
    if not isinstance(payload, dict):
        return False
    obj = payload.get("object")
    return payload.get("type") == "Update" and isinstance(obj, dict) and obj.get("type") == "Person"


def held_for_suspension(actor, payload) -> bool:
    """Whether ``payload`` stays here for its author's suspension, or for its lifting.

    Only :data:`SENT_WHILE_SUSPENDED` and the account document leave.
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

    Bookwyrm calls ``to_model()`` on ``object``: a bare id raises, the follower waits for ever.
    """
    follow = {"type": "Follow", "actor": remote_actor_id, "object": actor_url}
    if follow_id := activity.get("id"):
        follow["id"] = follow_id
    return follow


def _follow_on_file(actor: FediActor, follower: FediFollower) -> str:
    """Return the id of the Follow ``follower`` sent ``actor``, read off the inbox.

    Pleroma, Akkoma and Bookwyrm drop an answer without it.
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

    A repeated Follow from a follower is its server checking: answered as before.
    """
    return follower.state != FediFollower.ACCEPTED and (
        get_or_create_profile(actor.user).approves_followers
        or kept_away(follower.remote_actor_id) == LIMIT
    )


def answer_follow(
    actor: FediActor, follower: FediFollower, kind: Literal["Accept", "Reject"]
) -> None:
    """Send ``follower`` the ``Accept`` or ``Reject`` of the Follow it sent ``actor``.

    Quotes the Follow by the id kept on the row: a member may answer days later.
    """
    if not follower.follow_ap_id:
        follower.follow_ap_id = _follow_on_file(actor, follower)
        if follower.follow_ap_id:
            follower.save(update_fields=["follow_ap_id"])
    activity = {"id": follower.follow_ap_id} if follower.follow_ap_id else {}
    answer = {
        "@context": AP_CONTEXT,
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

    On the worker: the posts go out spaced apart, which no request should wait through.
    """
    _queue(backfill_posts, follower.id)


def take_post(
    actor: FediActor, activity: dict, signed_actor: dict, *, released: bool = False
) -> dict:
    """Take in a post, an edit of one, or its deletion, from another server.

    Run once a delivery is verified and not held, or when a moderator releases it (``released``).
    """
    actor_url = actor.actor_id
    activity_type = activity.get("type", "")
    remote_actor_id = activity.get("actor")
    if isinstance(remote_actor_id, dict):
        remote_actor_id = remote_actor_id.get("id")
    obj = activity.get("object")
    obj_id = obj.get("id") if isinstance(obj, dict) else obj

    # An answer to one of our notes is addressed to us, whoever wrote it: taken before who follows
    # whom.
    answered = withdrawn = False
    if activity_type in ("Create", "Update") and isinstance(obj, dict):
        # A note let through may have been fetched along its thread while held, and nobody was told.
        tell = released and activity_type == "Create"
        reply = ingest_reply(carrying_addressing(activity, obj), author=signed_actor, tell=tell)
        answered = reply is not None
        # A copy arriving after its author took the answer back.
        withdrawn = answered and reply.deleted_at is not None
    elif activity_type == "Delete":
        answered = forget_reply(obj_id or "", author_actor_id=remote_actor_id or "")
        # An answer takes its own lines down (``forget_reply``); this covers a note that only named
        # somebody, narrowed to the sender's: a signature does not say what they may remove.
        notify.forget_event(obj_id or "", by=remote_actor_id or "")
        notify.forget_post(obj_id or "", by=remote_actor_id or "")
        # The post goes whether or not anybody here follows its author, narrowed to what the sender
        # wrote; an answer is both a thread line and a feed post.
        forget_remote_object(remote_actor_id or "", obj_id or "")

    # A post is kept when somebody here follows its author: more would let strangers fill the
    # database.
    followed = (
        bool(remote_actor_id)
        and FediFollowing.objects.filter(
            remote_actor_id=remote_actor_id, state=FediFollowing.ACCEPTED
        ).exists()
    )
    taken = activity_type in ("Create", "Update") and not answered and isinstance(obj, dict)
    if followed and taken:
        record_remote_activity(remote_actor_id, activity)

    # A mention is kept as Mastodon keeps it though nobody follows its author
    # (``fedi.services.mentions``), once the member was told: a muted account writes nothing. An
    # answer naming a member tells them too; one answering them already did (one line per note).
    named = (
        not withdrawn
        and activity_type in ("Create", "Update")
        and isinstance(obj, dict)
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
    """Process an inbound ActivityPub message, stored in :class:`~fedi.models.FediInboxActivity`.

    HTTP signatures are verified first (ActivityPub §7.1.1), before any side effect.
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
        # A copy of this task the broker handed back must not hold or take in a message past its
        # moderator.
        log_evt("inbox.process.decided", inbox_activity_id=rec.id, status=rec.status)
        return True

    body_bytes = rec.body.encode()
    # Header names are case-insensitive (draft-cavage-12 lists them lowercase); JSON storage keeps
    # the sender's case.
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
        # It has just signed something, so the key is theirs: later GETs are checked against it with
        # no fetch.
        remember_key(
            key_id,
            signed_actor.get("id") or "",
            (signed_actor.get("publicKey") or {}).get("publicKeyPem") or "",
        )
        heard_from(key_id)
        if rec.held_sender and not rec.held_reasons:
            rec.held_sender = rec.held_note_id = ""
            FediInboxActivity.objects.filter(pk=rec.pk).update(held_sender="", held_note_id="")
    except HttpSignatureError as exc:
        if _may_wait(rec, headers, exc):
            _wait_for_the_key(rec, exc)
            raise self.retry(countdown=_calc_backoff(rec.retry_count)) from exc
        # Nobody vouches for it: kept, a forged megabyte per member named would stay for good.
        rec.body = ""
        FediInboxActivity.objects.filter(pk=rec.pk).update(body="")
        _settle(rec, FediInboxActivity.FAILED, str(exc))
        log_evt("inbox.verify.failed", inbox_activity_id=rec.id, error=str(exc))
        return False

    try:
        activity = json.loads(rec.body)
    except Exception as exc:
        _settle(rec, FediInboxActivity.FAILED, f"invalid json: {exc}")
        log_evt("inbox.activity.parse.error", inbox_activity_id=rec.id, error=str(exc))
        return False

    actor = rec.actor
    actor_url = actor.actor_id
    canonicalize_local_actor(actor, save=True)

    activity_type = activity.get("type", "")
    if activity_type in ("Create", "Update") and isinstance(activity, dict):
        activity = delivered_blind(activity, actor_url)
    remote_actor_id = activity.get("actor")
    log_evt("inbox.activity.parsed", inbox_activity_id=rec.id, type=activity_type)
    if isinstance(remote_actor_id, dict):
        remote_actor_id = remote_actor_id.get("id")
    obj = activity.get("object")
    obj_id = obj.get("id") if isinstance(obj, dict) else obj

    # A valid signature proves who held the key, nothing more: every branch acts on the actor the
    # *body* names, or any instance could sign with its own key and speak in another's name.
    signer_id = signed_actor.get("id") or key_id.split("#", 1)[0]
    if not same_actor(remote_actor_id, signer_id):
        _settle(
            rec, FediInboxActivity.FAILED, f"actor {remote_actor_id} is not the signer {signer_id}"
        )
        log_evt(
            "inbox.actor.mismatch",
            inbox_activity_id=rec.id,
            type=activity_type,
            actor=remote_actor_id,
            signer=signer_id,
        )
        return False

    # An account suspended on its own, its server not: its deliveries pass unless the key is named
    # after it.
    if is_suspended(signer_id):
        _settle(rec, FediInboxActivity.PROCESSED)
        log_evt("inbox.account.suspended", inbox_activity_id=rec.id, type=activity_type)
        return True

    # Nothing reaches a suspended member: a follow request is turned away below, the rest dropped
    # here, save what takes something back, settles a follow they have, or is for the moderators.
    suspended_here = is_suspended(actor_url)
    if suspended_here and not heard_while_suspended(activity):
        _settle(rec, FediInboxActivity.PROCESSED)
        log_evt("inbox.recipient.suspended", inbox_activity_id=rec.id, type=activity_type)
        return True

    try:
        if activity_type == "Accept":
            settled = _follow_answered(actor, remote_actor_id, obj).update(
                state=FediFollowing.ACCEPTED, last_error=""
            )
            _settle(rec, FediInboxActivity.PROCESSED)
            log_evt(
                "inbox.accept.processed",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
            )
            if settled:
                notify.follow_accepted(actor.user, notify.remote_brief(signed_actor))
                # ActivityPub delivers only what comes next: read what the account posted before.
                _queue(sync_remote_actor_task, remote_actor_id)
            return True

        if activity_type == "Reject":
            # ActivityPub §7.1: the target refused; drop the request so the member is not left on a
            # pending badge.
            removed, _ = _follow_answered(actor, remote_actor_id, obj).delete()
            _settle(rec, FediInboxActivity.PROCESSED)
            log_evt(
                "inbox.reject.processed",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
                removed=removed,
            )
            return True

        if activity_type == "Flag":
            # Another server's moderators passing on a report about one of ours: kept for ours,
            # never answered.
            report = take_report(activity, remote_actor_id or "")
            _settle(rec, FediInboxActivity.PROCESSED)
            log_evt(
                "inbox.flag.processed",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
                kept=report is not None,
            )
            return True

        if activity_type == "Block":
            # ActivityPub §7.5: the peer carries nothing between the two again. Never answered: a
            # statement, not a request.
            record_block(actor, remote_actor_id or "")
            _settle(rec, FediInboxActivity.PROCESSED)
            log_evt(
                "inbox.block.recorded",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
            )
            return True

        if activity_type == "Undo":
            # What it takes back, still waiting for its sender's key, must not land after it.
            drop_held(remote_actor_id or "", obj_id or "")
            # ActivityPub §7.12: an Undo of a Follow ends the subscription; the object may be the
            # Follow or its id.
            undone = obj if isinstance(obj, dict) else {}
            follows = FediFollower.objects.filter(
                actor=actor, remote_actor_id=remote_actor_id or ""
            )
            if remote_actor_id and (
                undone.get("type") == "Follow"
                or (
                    not undone.get("type")
                    and bool(obj_id)
                    and follows.filter(follow_ap_id=obj_id).exists()
                )
            ):
                follows.delete()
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
                notify.forget_event(obj.get("id") if isinstance(obj, dict) else (obj_id or ""))
                log_evt(
                    "inbox.undo.reaction",
                    inbox_activity_id=rec.id,
                    remote_actor_id=remote_actor_id,
                )
            _settle(rec, FediInboxActivity.PROCESSED)
            return True

        if activity_type in ("Like", "Announce"):
            # A reaction belongs to the note it names, whoever left it.
            kept = record_reaction(activity, remote_actor_id or "", reactor=signed_actor)
            # No reaction was kept as the note is not ours; a boost is still a post, which a
            # follower of its author wants.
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
            _settle(rec, FediInboxActivity.PROCESSED)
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
            return _take_follow(
                self,
                rec,
                headers,
                activity,
                signed_actor,
                remote_actor_id=remote_actor_id,
                obj_id=obj_id,
                suspended_here=suspended_here,
            )

        # A peer whose profile moved sends the whole actor document back (ActivityPub §6.3); it is
        # not a post.
        if activity_type == "Update" and names_the_actor(obj, remote_actor_id):
            moved = absorb_actor_update(remote_actor_id, obj)
            _settle(rec, FediInboxActivity.PROCESSED)
            log_evt(
                "inbox.profile.updated",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
                moved=moved,
            )
            return True

        # An account deleted is announced as a Delete naming the person, not anything they wrote.
        if activity_type == "Delete" and same_actor(obj_id, remote_actor_id):
            forget_remote_actor(remote_actor_id or "")
            _settle(rec, FediInboxActivity.PROCESSED)
            log_evt(
                "inbox.profile.deleted",
                inbox_activity_id=rec.id,
                remote_actor_id=remote_actor_id,
            )
            return True

        # A peer saying something left one of their shelves touches no note: taken before the post
        # branch.
        if activity_type == "Remove":
            cleared = absorb_removal(remote_actor_id or "", activity)
            _settle(rec, FediInboxActivity.PROCESSED)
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
                # Decided before anything of the note is stored or told: a held note is nothing yet,
                # and releasing it runs what follows.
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
            _settle(rec, FediInboxActivity.PROCESSED)
            log_evt("inbox.object.processed", inbox_activity_id=rec.id, **taken)
            return True

        # Unknown types are acknowledged without processing.
        _settle(rec, FediInboxActivity.PROCESSED)
        log_evt(
            "inbox.activity.unknown",
            inbox_activity_id=rec.id,
            type=activity_type,
        )
        return True

    except Retry:
        raise
    except Exception as exc:  # pragma: no cover - unexpected errors
        rec.retry_count += 1
        rec.last_error = str(exc)
        kept = FediInboxActivity.objects.filter(pk=rec.pk)
        if rec.retry_count >= MAX_RETRY:
            rec.status = FediInboxActivity.FAILED
            kept.update(status=rec.status, retry_count=rec.retry_count, last_error=rec.last_error)
            log_evt("inbox.exception", inbox_activity_id=rec.id, error=str(exc))
            return False
        kept.update(
            retry_count=rec.retry_count, last_error=rec.last_error, updated_at=timezone.now()
        )
        next_backoff_s = _calc_backoff(rec.retry_count)
        log_evt(
            "inbox.exception",
            inbox_activity_id=rec.id,
            error=str(exc),
            next_backoff_s=next_backoff_s,
        )
        raise self.retry(exc=exc, countdown=next_backoff_s) from exc


def _settle(rec: FediInboxActivity, status: str, error: str = "") -> None:
    """Write how a delivery was taken in.

    Not a save: ``drop_held`` may have dropped the row meanwhile, and ``save`` would raise.
    """
    rec.status, rec.last_error = status, error
    FediInboxActivity.objects.filter(pk=rec.pk).update(status=status, last_error=error)


def _take_follow(
    task,
    rec: FediInboxActivity,
    headers: CaseInsensitiveMapping,
    activity: dict,
    signed_actor: dict,
    *,
    remote_actor_id: str | None,
    obj_id: str | None,
    suspended_here: bool,
) -> bool:
    """Answer a ``Follow`` of one of our members: accept, wait for their approval, or refuse."""
    actor = rec.actor
    actor_url = actor.actor_id
    inbox_url = shared_inbox = target_inbox_url = ""
    remote_actor = {}
    if remote_actor_id:
        try:
            remote_actor = fetch_actor(remote_actor_id)
        except HttpSignatureError as exc:
            remote_actor = signed_actor if signed_actor.get("inbox") else {}
            # Accepted without an inbox, the follow would never be answered.
            if not remote_actor and exc.temporary:
                if _may_wait(rec, headers, exc):
                    _wait_for_the_key(rec, exc)
                    raise task.retry(countdown=_calc_backoff(rec.retry_count)) from exc
                _settle(rec, FediInboxActivity.FAILED, str(exc))
                log_evt("inbox.follow.unanswerable", inbox_activity_id=rec.id)
                return False
        inbox_url = remote_actor.get("inbox") or ""
        shared_inbox = remote_actor.get("endpoints", {}).get("sharedInbox", "")
        target_inbox_url = inbox_url or shared_inbox
    if (
        suspended_here
        and actor.followers.filter(
            remote_actor_id=remote_actor_id or "", state=FediFollower.ACCEPTED
        ).exists()
    ):
        # Its server checking a follow it has: kept through the suspension, left unanswered,
        # not refused.
        _settle(rec, FediInboxActivity.PROCESSED)
        log_evt("inbox.follow.kept", inbox_activity_id=rec.id)
        return True
    # A follow from an account our member blocked, or any new one while suspended, is
    # refused as any unanswerable one is.
    if (
        not obj_id
        or not same_host_path(obj_id, actor_url)
        or kept_apart(actor, remote_actor_id or "")
        or suspended_here
    ):
        # ActivityPub §7.5: MUST send Reject when a follow cannot be accepted.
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
        _settle(rec, FediInboxActivity.PROCESSED)
        log_evt(
            "inbox.follow.rejected",
            inbox_activity_id=rec.id,
            remote_actor_id=remote_actor_id,
        )
        return True
    follower = None
    if remote_actor_id:
        follower, created = FediFollower.objects.get_or_create(
            actor=actor,
            remote_actor_id=remote_actor_id,
            defaults={
                "inbox": target_inbox_url,
                "shared_inbox": shared_inbox,
            },
        )
        # Its server asking again for a follow it has: answered, as Mastodon does, and nothing more.
        again = not created and follower.state == FediFollower.ACCEPTED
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
                if not again:
                    start_reading(follower)
            if not again:
                notify.followed(actor.user, brief)

    _settle(rec, FediInboxActivity.PROCESSED)
    log_evt(
        "inbox.follow.pending"
        if follower is not None and follower.state == FediFollower.PENDING
        else "inbox.follow.accepted",
        inbox_activity_id=rec.id,
        remote_actor_id=remote_actor_id,
        follower_id=getattr(follower, "id", None),
    )
    return True


def _follow_answered(actor: FediActor, remote_actor_id, answered) -> QuerySet[FediFollowing]:
    """Return our follow of ``remote_actor_id`` that an Accept or Reject's object names.

    An embedded Follow or that Follow's id, as Mastodon reads it: never a Like or a reply.
    """
    follows = FediFollowing.objects.filter(actor=actor, remote_actor_id=remote_actor_id or "")
    if not remote_actor_id:
        return follows.none()
    if isinstance(answered, dict) and answered.get("type") == "Follow":
        if answered.get("actor") not in (None, actor.actor_id):
            return follows.none()
        named = follows.filter(follow_ap_id=answered.get("id") or "-")
        # A server answering under the id of an earlier follow still means this one.
        return named if named.exists() else follows
    named = (
        answered.get("id") if isinstance(answered, dict) and not answered.get("type") else answered
    )
    if not isinstance(named, str) or not named:
        return follows.none()
    return follows.filter(follow_ap_id=named)


def _may_wait(rec: FediInboxActivity, headers, error: HttpSignatureError) -> bool:
    """Whether a delivery whose key could not be read is kept and tried again, for about an hour."""
    key_id = parse_signature_header(headers.get("Signature") or "").get("keyId") or ""
    return error.whole_server and rec.retry_count + 1 < MAX_RETRY and heard_from_before(key_id)


def _wait_for_the_key(rec: FediInboxActivity, error: HttpSignatureError) -> None:
    """Count one more try of ``rec``, named so a ``Delete`` or ``Undo`` taken first drops it."""
    rec.retry_count += 1
    rec.last_error = str(error)
    try:
        activity = json.loads(rec.body)
    except ValueError:
        activity = None
    obj = activity.get("object") if isinstance(activity, dict) else None
    if isinstance(obj, dict) and activity.get("type") in ("Create", "Update"):
        rec.held_sender = held_address(activity.get("actor"))
        rec.held_note_id = held_address(obj.get("id"))
    elif isinstance(activity, dict) and activity.get("type") in TAKEN_BACK_BY_UNDO:
        rec.held_sender = held_address(activity.get("actor"))
        rec.held_note_id = held_address(activity.get("id"))
    # Not a save: a Delete may have dropped the row meanwhile.
    FediInboxActivity.objects.filter(pk=rec.pk).update(
        retry_count=rec.retry_count,
        last_error=rec.last_error,
        held_sender=rec.held_sender,
        held_note_id=rec.held_note_id,
        updated_at=timezone.now(),
    )
    log_evt(
        "inbox.verify.waiting",
        inbox_activity_id=rec.id,
        error=str(error),
        retry=rec.retry_count,
    )


def _take_released(rec: FediInboxActivity) -> None:
    """Take in one delivery a moderator let through, as the inbox would have taken it.

    Dropped instead if the sender or member was suspended while it waited.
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


# A key is read again at most this often, however many deliveries it fails to sign.
RELEARN_KEY_EVERY_S = 10 * 60


def relearn_key_soon(key_id: str) -> None:
    """Have a worker read the key at ``key_id`` again: a delivery it failed may be signed anew."""
    marker = "fedi:relearn-key:" + hashlib.sha256(key_id.encode()).hexdigest()
    if cache.add(marker, 1, RELEARN_KEY_EVERY_S):
        _queue(relearn_key, key_id)


@shared_task(**KILLED_MEANS_UNDONE)
def relearn_key(key_id: str) -> bool:
    """Hold the key its owner publishes at ``key_id`` now, in place of the one held."""
    try:
        signer, _ = signing_actor(key_id, refresh=True)
    except HttpSignatureError as exc:
        log_evt("signature.key.relearn_failed", key_id=key_id, error=str(exc))
        return False
    return remember_key(key_id, signer["id"], signer["publicKey"]["publicKeyPem"])


@shared_task(bind=True, max_retries=MAX_RETRY, **KILLED_MEANS_UNDONE)
def take_released(self, inbox_activity_id) -> bool:
    """Take in a held delivery a moderator released (``fedi.services.spam.release_held``).

    Earlier held deliveries of the same note go first: an edit before its note would be the note.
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

    ``first_sight`` is unused: whether the follower holds the post decides the verb.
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

        # The fanout's rule again: a retry or `manage.py redeliver` knows nothing of what has since
        # happened to the post.
        if act.deleted_at and act.type not in WITHDRAWALS:
            d.status = FediDelivery.FAILED
            d.last_error = "Withdrawn before it was sent"
            d.save(update_fields=["status", "last_error"])
            log_evt("delivery.skip.withdrawn", follower_id=fol.id, activity_id=act.id)
            return False
        # The settings page promises nothing leaves while the switch is off, a queued send or catch-
        # up included.
        if act.type not in ANSWERS_AND_WITHDRAWALS and not may_deliver(act.actor.user):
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
        # Likewise a follower removed or never let in; still owed: the answer to their Follow and
        # taking back what they hold.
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
            except HttpSignatureError as exc:
                if not _gives_up(exc, d.retry_count + 1):
                    d.retry_count += 1
                    d.status = FediDelivery.QUEUED
                    d.last_error = str(exc)[:500]
                    d.next_backoff_s = _calc_backoff(d.retry_count)
                    d.save(update_fields=["status", "retry_count", "last_error", "next_backoff_s"])
                    log_evt(
                        "delivery.retry.no_actor",
                        follower_id=fol.id,
                        retry=d.retry_count,
                        next_backoff_s=d.next_backoff_s,
                    )
                    raise self.retry(countdown=d.next_backoff_s) from exc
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
        # Read here, not at the fanout: a retry sends the post as it stands, maybe an edit, to a
        # follower who may lack the copy.
        unseen = not holds(act, fol.remote_actor_id)
        # A post sent a peer for the first time may be an old one: its collections as they stand.
        payload = served([as_first_sight(act.payload, act.ap_id)])[0] if unseen else act.payload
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
            final = refused_for_good(d.last_http_status) or d.retry_count >= MAX_RETRY
            d.status = FediDelivery.FAILED if final else FediDelivery.QUEUED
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
                refused_for_good=refused_for_good(d.last_http_status),
                next_backoff_s=next_backoff_s,
            )
            if d.status == FediDelivery.QUEUED:
                raise self.retry(countdown=next_backoff_s)
            return False
    except Retry:
        # `self.retry` signals by raising, and a `Retry` is an `Exception`: the handler below would
        # log it as a surprise and reschedule on the task's own attempts.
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

    The relationship row exists before this runs; only the network call is retried here.
    """
    try:
        following = FediFollowing.objects.select_related("actor", "actor__user").get(
            id=following_id
        )
    except FediFollowing.DoesNotExist:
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
            # The server answered that nobody is there (RFC 9110 §15.5.5): asking again will not
            # change it.
            return _fail_follow(following, FediFollowing.NO_SUCH_ACCOUNT)
        trouble = (
            FediFollowing.SERVER_SILENT if exc.status is None else FediFollowing.SERVER_REFUSED
        )
        if _gives_up(exc, self.request.retries):
            return _fail_follow(following, trouble, status=exc.status)
        return _retry_follow(self, following, trouble)

    remember_actor(target, document)
    target_inbox = inbox_for(document)
    if not target_inbox:
        return _fail_follow(following, FediFollowing.SERVER_REFUSED)
    if delivery_paused(target_inbox):
        # The fetch lifted a pause its failures earned; one that stands was a moderator's, and
        # retrying will not lift it.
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
    if refused_for_good(status):
        return _fail_follow(following, FediFollowing.SERVER_REFUSED, status=status)
    return _retry_follow(self, following, FediFollowing.SERVER_REFUSED, status=status)


def _gives_up(error: HttpSignatureError, attempts: int) -> bool:
    """Whether a send stops after its target's actor could not be read, ``attempts`` made so far.

    Tried again only while asking later may succeed: a held host, no answer, a ``5xx``.
    """
    return not error.temporary or attempts >= MAX_RETRY


def _retry_follow(task, following, trouble, *, status=None):
    """Record ``trouble`` on ``following`` and retry until the budget runs out."""
    if task.request.retries >= MAX_RETRY:
        return _fail_follow(following, trouble, status=status)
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


def _fail_follow(following, trouble, *, status=None):
    """Stop trying, leave the request pending, and say why it never left.

    Stored marked as finished with, so the page tells a reader whether to wait or to try again.
    """
    following.last_error = f"{FediFollowing.GAVE_UP}{trouble}"
    following.save(update_fields=["last_error", "updated_at"])
    log_evt("follow.send.failed", following_id=following.id, error=trouble, status=status)
    return False


@shared_task(bind=True, max_retries=MAX_RETRY, time_limit=SEND_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def send_undo_follow(self, actor_id, target_actor_id, follow_ap_id):
    """Deliver an ``Undo`` of a ``Follow`` (ActivityPub §6.10, §7.12).

    Takes plain values: the local relationship is dropped first.
    """
    try:
        actor = FediActor.objects.select_related("user").get(id=actor_id)
    except FediActor.DoesNotExist:
        return False

    log_evt("unfollow.send.attempt", actor_id=actor_id, remote_actor=target_actor_id)
    try:
        target_inbox = inbox_for(fetch_actor(target_actor_id))
    except HttpSignatureError as exc:
        if _gives_up(exc, self.request.retries):
            log_evt("unfollow.send.failed", remote_actor=target_actor_id, error=str(exc))
            return False
        raise self.retry(exc=exc, countdown=_calc_backoff(self.request.retries + 1)) from exc

    if not target_inbox:
        return False

    payload = {
        "@context": AP_CONTEXT,
        "id": undo_id(actor, follow_ap_id),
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
    if refused_for_good(status) or self.request.retries >= MAX_RETRY:
        log_evt("unfollow.send.failed", remote_actor=target_actor_id, status=status)
        return False
    raise self.retry(countdown=_calc_backoff(self.request.retries + 1))


@shared_task(bind=True, max_retries=MAX_RETRY, time_limit=SEND_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def send_to_actor(self, actor_id, target_actor_id, payload):
    """Deliver one activity to one account's inbox, retrying with backoff.

    For a Like, boost or reply to a non-follower; no ``actor_id`` sends as the server.
    """
    if actor_id is None:
        actor = FediInstanceActor.current()
    else:
        try:
            actor = FediActor.objects.select_related("user").get(id=actor_id)
        except FediActor.DoesNotExist:
            return False

    kind = payload.get("type", "") if isinstance(payload, dict) else ""
    # Nothing a member does reaches a suspended account; a report passed on by the server goes to
    # the moderators there.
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
        if _gives_up(exc, self.request.retries):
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
    if refused_for_good(status) or self.request.retries >= MAX_RETRY:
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


# How many stretches of one account's outbox a single visit may set off: it bounds an outbox that
# pages without end.
MAX_SYNC_CHAIN = 25
# What one task reading a peer may hold its worker for: a server answering each page just inside the
# bound would hold it half an hour a stretch.
OUTBOX_STRETCH_TIME_LIMIT = 10 * 60
POST_READ_TIME_LIMIT = 5 * 60


@shared_task(bind=True, max_retries=2, time_limit=OUTBOX_STRETCH_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def sync_remote_actor_task(self, actor_id, depth=0):
    """Refresh a remote actor and backfill its outbox out of band.

    Reads a stretch at a time and asks for the next itself.
    """
    from fedi.services.remote_sync import sync_remote_actor

    result = sync_remote_actor(actor_id)
    if result.get("more") and depth < MAX_SYNC_CHAIN:
        if "retry_in" in result:
            _queue_after(result["retry_in"], sync_remote_actor_task, actor_id, depth + 1)
        else:
            _queue(sync_remote_actor_task, actor_id, depth + 1)
    return result


# What one sweep may re-read: a page marks everything it draws due, so the ceiling bounds other
# servers' bandwidth.
REFRESH_SWEEP_LIMIT = getattr(settings, "FEDI_REFRESH_SWEEP_LIMIT", 50)
# A backstop under a sweep every read already bounds (``fedi.services.refresher._http_get_ap``).
REFRESH_TIME_LIMIT = 30 * 60


@shared_task(bind=True, max_retries=2, time_limit=REFRESH_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def refresh_due_remotes(self, limit: int = REFRESH_SWEEP_LIMIT):
    """Read again the remote things that have fallen due.

    Pages only mark things due (:mod:`fedi.swr`); a missed ``Delete`` is never noticed otherwise.
    """
    from fedi.services.refresher import refresh_remote_batch

    return refresh_remote_batch(limit=limit)


@shared_task(bind=True, max_retries=2, time_limit=REFRESH_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def refresh_remote_states(self, state_ids):
    """Read again exactly the remote rows somebody asked about.

    Rows their host's budget turns away are asked for again once it has room.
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

    Retried a little over an hour; later is left to the next edit or ``backfill_remote_reviews``.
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

    ``height`` and ``named_from`` keep defaults: tasks already queued may lack them.
    """
    from fedi.answers import absorb_answered_note

    return absorb_answered_note(note_id, height, named_from)


@shared_task(bind=True, max_retries=2, time_limit=POST_READ_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def fetch_thread_task(self, note_id):
    """Read the conversation under a peer's post, out of band.

    Bounds: :mod:`fedi.services.threads`.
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
    """Run ``task`` through the broker, or inline without one; return whether it was queued."""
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


# A list's post is dated by the list, and only a server holding a copy keeps its edits: one made in
# March is not among a November follower's newest posts.
LISTS_IN_CATCH_UP = 50
CATCH_UP_SPACING_S = 0.2


@shared_task(**KILLED_MEANS_UNDONE)
def backfill_posts(follower_id, limit: int = 20, max_age_days: int = 90) -> int:
    """Push the newest posts, then every list, to a newly accepted MovieBuff or NeoDB follower."""
    try:
        fol = FediFollower.objects.select_related("actor").get(id=follower_id)
    except FediFollower.DoesNotExist:
        return 0

    if (
        fol.state != FediFollower.ACCEPTED
        or not may_deliver(fol.actor.user)
        or is_suspended(fol.actor.actor_id)
    ):
        return 0
    local = urlparse(fol.remote_actor_id).hostname == urlparse(settings.ACTIVITYPUB_DOMAIN).hostname
    # Mastodon files posts that beat the ``Accept`` into the follower's home feed.
    peer = FediRemoteActor.objects.filter(id=fol.remote_actor_id).first()
    if not local and not (peer and peer.publishes_entries):
        return 0

    # An edit rewrites a note's activity in place, so a touched entry stays an ``Update``: filtering
    # on ``Create`` hid it. Sent as ``Create`` to a server without it, else ``Update``.
    standing = FediActivity.objects.filter(
        actor=fol.actor,
        type__in=("Create", "Update"),
        payload__object__type="Note",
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
    if not local:
        # A server keeps one copy for all its accounts: what it holds as it stands is not resent.
        held = set(
            FediReach.objects.filter(
                activity__in=activities,
                server=server_of(fol.remote_actor_id),
                created_at__gte=F("activity__updated_at"),
            ).values_list("activity_id", flat=True)
        )
        activities = [act for act in activities if act.id not in held]
    delivered = 0
    log_evt("backfill.start", follower_id=fol.id, activities=len(activities))
    for position, act in enumerate(activities):
        if local:
            deliver_activity_locally(act.id, fol.id)
        else:
            # Spaced in the broker so they arrive oldest first; sleeping would hold a shared worker
            # fourteen seconds.
            deliver_activity.apply_async(
                args=(act.id, fol.id), countdown=position * CATCH_UP_SPACING_S
            )
        delivered += 1
    log_evt("backfill.done", follower_id=fol.id, delivered=delivered)
    return delivered


@shared_task(bind=True, max_retries=MAX_RETRY, time_limit=SEND_TIME_LIMIT, **KILLED_MEANS_UNDONE)
def deliver_farewell(self, farewell_id):
    """Post one ``Delete`` of an actor to one inbox, after the account has gone.

    Nothing may rebuild the request (:class:`~fedi.models.FediFarewell`).
    """
    farewell = FediFarewell.objects.filter(id=farewell_id, sent_at__isnull=True).first()
    if farewell is None:
        # Already delivered, or the operator cleared it.
        return False

    inbox = farewell.inbox
    log_evt("farewell.attempt", farewell_id=farewell.id, target_inbox_url=inbox)
    resp = post_as_it_was_signed(inbox, farewell.body.encode(), farewell.headers)
    farewell.attempts += 1
    status = getattr(resp, "status_code", None)
    if resp is not None and 200 <= resp.status_code < 300:
        # Said, so it goes: the row names the member, and the log line is what a server was told.
        farewell.delete()
        log_evt("farewell.sent", farewell_id=farewell_id, target_inbox_url=inbox, status=status)
        return True

    farewell.last_http_status = status
    farewell.last_error = getattr(resp, "text", "")[:500] if resp is not None else "request failed"
    farewell.last_attempt_at = timezone.now()
    farewell.save(update_fields=["attempts", "last_attempt_at", "last_http_status", "last_error"])
    if refused_for_good(status) or timezone.now() - farewell.created_at >= FAREWELL_WINDOW:
        # Refused for good, or past the window where nothing can re-sign: the row goes, leaving the
        # log line of who still believes.
        attempts = farewell.attempts
        farewell.delete()
        log_evt(
            "farewell.gave_up",
            farewell_id=farewell_id,
            target_inbox_url=inbox,
            attempts=attempts,
            status=status,
        )
        return False
    raise self.retry(countdown=_calc_backoff(farewell.attempts))


@shared_task(**KILLED_MEANS_UNDONE)
def sweep_farewells():
    """Take back the farewells no worker is holding.

    On a timer, since what it repairs is a lost task.
    """
    return pick_up_the_stranded()


@shared_task(**KILLED_MEANS_UNDONE)
def read_peer_lists() -> int:
    """Queue a read of each peer's list whose titles are owed, and say how many.

    On a timer, never from the inbox: what is owed is a column, so a lost read is queued again.
    """
    now = timezone.now()
    claimed = claim_due(now=now)
    for remote_list_id in claimed:
        _queue(read_remote_list_task, remote_list_id, claimed_until(now).isoformat())
    return len(claimed)


@shared_task(time_limit=READ_TIME_LIMIT.total_seconds(), **KILLED_MEANS_UNDONE)
def read_remote_list_task(remote_list_id, claim=None):
    """Read one peer's list: walk its pages if owed, then look its titles up.

    ``claim`` is the sweep's stamp; a read already queued may lack it.
    """
    return read_remote_list(
        remote_list_id,
        now=timezone.now(),
        claim=datetime.fromisoformat(claim) if claim else None,
    ).outcome


@shared_task(**KILLED_MEANS_UNDONE)
def learn_accounts(pairs) -> int:
    """Look up accounts a member named that nobody here had seen, so the next mention links.

    One WebFinger each, never retried: a name that does not answer stays words.
    """
    learned = 0
    for username, host in pairs[:LEARNED_MAX]:
        if FediRemoteActor.objects.filter(username__iexact=username, host__iexact=host).exists():
            continue
        if is_suspended(f"https://{host}/"):
            continue
        # Each rewrite of a post names its accounts again: one lookup a day for each name.
        if not cache.add(f"fedi:learn:{username.lower()}@{host.lower()}", True, LEARN_AGAIN_AFTER):
            continue
        try:
            actor_id, document, _name, _avatar = discover_actor(username, host)
        except Http404:
            log_evt("mention.unknown", host=host)
            continue
        learned += remember_actor(actor_id, document) is not None
    return learned
