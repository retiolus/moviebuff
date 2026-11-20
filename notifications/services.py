"""Raising a notification, and taking one back.

Every notification on this server is raised from here, and nothing else writes
to the table. There are only a handful of moments when one becomes true, and
each of them is a function below — because the same moment happens twice, once
for an account here and once for a peer's, and the two arrive by different
roads. A like from another server comes through the inbox; a like from the desk
next door never leaves the process. Filing them at the inbox alone would have
told a member about half of what happens to them.

Most come from what another account does; the moderators' decisions, a closed
report, an appeal's answer and a finished export are told by the server itself
(:func:`tell_member`), with no actor behind them. The staff's alerts
(:func:`alert_staff`) are written for whoever the moderation app names.

Nothing here fetches anything. What a row needs of whoever acted is copied out
of the actor document the caller already has in hand, so a notification never
costs a request — least of all inside one.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from django.contrib.auth.base_user import AbstractBaseUser
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from fedi.cards import local_author, note_movie, remote_author
from fedi.models import FediActor, FediReply
from fedi.services.blocks import kept_from
from fedi.services.domains import is_suspended, unheard_by
from fedi.services.pieces import list_envelope_in
from fedi.services.profiles import icon_url
from fedi.services.replies import local_note_activity
from fedi.services.spam import quoted_text
from fedi.services.tv import tv_reference
from fedi.utils import same_actor
from fedi.utils_remote import account_name
from moviebuff.logs import log_evt

from .alerts import ALERT_KINDS
from .alerts import SWITCH_FOR as ALERT_SWITCH_FOR
from .alerts import wants as alerts_wanted
from .models import GROUP_WINDOW_HOURS, Notification
from .told import TOLD_BY_THE_SERVER

GROUP_WINDOW = timedelta(hours=GROUP_WINDOW_HOURS)

# How much of an answer a line shows. Enough to tell two conversations apart,
# and not enough for a peer to write a page of prose into somebody's sidebar.
EXCERPT_CHARS = 160


# What a line may be made to lead to. A mention carries the address its own
# author wrote, and an ``href`` a stranger chose is a script waiting to be
# clicked unless the scheme is read. A path of ours is allowed and a
# protocol-relative one is not: "//elsewhere" begins like a path and ends up on
# somebody else's server.
_LINKABLE = ("https://", "http://")


def _text(value, *, limit: int = 500) -> str:
    """Return what a field says, if it says it in words and not too many."""
    return value[:limit] if isinstance(value, str) else ""


# --- Who did it --------------------------------------------------------------


def local_brief(user) -> dict:
    """Return how a notification names one of this server's own members."""
    profile = getattr(user, "userprofile", None)
    actor = getattr(user, "fediactor", None)
    return {
        **local_author(
            user.username,
            display_name=getattr(profile, "name", "") or "",
            avatar=getattr(profile, "avatar_url", "") or "",
        ),
        "actor_id": getattr(actor, "actor_id", "") or "",
    }


def remote_brief(document: dict) -> dict:
    """Return how a notification names a peer, read off their actor document.

    Whatever they call themselves is somebody else's text and is stored as
    text: it is escaped where it is drawn, never marked safe, and cut to the
    width of the column rather than trusted to be a name.
    """
    document = document if isinstance(document, dict) else {}
    # Every field is read as text or not at all. A peer serves this document,
    # and one that writes a number where a name goes must not be able to stop
    # an inbox worker part-way through a delivery.
    actor_id = _text(document.get("id"))
    name = _text(document.get("name"), limit=255) or _text(
        document.get("preferredUsername"), limit=255
    )
    return {
        # An account whose name no address here can hold has no handle and no page,
        # and the line about it still says who it was.
        "name": name,
        **remote_author(
            actor_id,
            _text(account_name(document)),
            display_name=name,
            avatar=icon_url(document),
        ),
        "actor_id": actor_id,
    }


def user_behind(actor_id: str):
    """Return the member an actor IRI names, when it names one of ours."""
    if not actor_id:
        return None
    row = FediActor.objects.filter(actor_id=actor_id).select_related("user").first()
    return row.user if row else None


# --- What it was about -------------------------------------------------------


def linkable(url) -> str:
    """Return an address only if it is one a reader may safely be sent to."""
    if not isinstance(url, str) or not url:
        return ""
    if url.startswith(_LINKABLE):
        return url
    return url if url.startswith("/") and not url.startswith("//") else ""


def excerpt(html: str | None) -> str:
    """Return the first line of a post as the plain text a list can show.

    Plain text: each entity read once, so a page escapes it once and a push shows it
    as it is, rather than ``it&#x27;s``.
    """
    text = quoted_text(html)
    return text if len(text) <= EXCERPT_CHARS else text[: EXCERPT_CHARS - 1].rstrip() + "…"


def subject_of(obj: dict) -> tuple[str, str]:
    """Return what a note is about and where it is read, without resolving it.

    Read off the note's own ``tag``, which every entry this server publishes
    carries, so naming what was liked never turns into a catalogue lookup — and
    never into a fetch, since a like is put on a post from inside a request.

    A post carrying a list is named by the list rather than by a piece of its sentence.
    """
    obj = obj if isinstance(obj, dict) else {}
    name, _ = note_movie(obj)
    if not name:
        _, name = tv_reference(obj)
    if not name:
        listed_as = list_envelope_in(obj).get("name")
        name = listed_as if isinstance(listed_as, str) else ""
    if not name:
        name = excerpt(obj.get("content"))
    return name[:200], (obj.get("id") or "")


# --- Raising one -------------------------------------------------------------


def _group(recipient, kind: str, object_id: str, now) -> tuple[str, object]:
    """Return the pile this event joins, opening a new one when the last is old."""
    latest = (
        Notification.objects.filter(recipient=recipient, kind=kind, object_id=object_id)
        .order_by("-created_at", "-pk")
        .only("group_key", "group_opened_at")
        .first()
    )
    if latest is not None and now - latest.group_opened_at < GROUP_WINDOW:
        return latest.group_key, latest.group_opened_at
    return f"{kind}:{object_id}:{uuid4().hex}", now


def notify(
    recipient,
    *,
    kind: str,
    ap_id: str,
    actor: dict,
    object_id: str = "",
    subject_url: str = "",
    subject_text: str = "",
) -> Notification | None:
    """Tell ``recipient`` that something happened. Returns the row, or ``None``.

    Nothing is written when there is nobody to tell, nothing to identify the
    event by, or when whoever acted is the person who would be told: a member
    liking their own post already knows. Nor when the recipient has blocked or
    muted whoever acted, or been blocked by them, or when whoever acted is on a
    server the moderators keep away (:func:`fedi.services.domains.unheard_by`).
    """
    actor = actor or {}
    actor_id = actor.get("actor_id") or ""
    ap_id = ap_id if isinstance(ap_id, str) else ""
    object_id = object_id if isinstance(object_id, str) else ""
    subject_text = subject_text if isinstance(subject_text, str) else ""
    if recipient is None or not ap_id or not actor_id:
        return None
    own_actor = getattr(recipient, "fediactor", None)
    own = getattr(own_actor, "actor_id", "")
    if own and same_actor(actor_id, own):
        return None
    # A request from a limited server is held for the member to answer, so it
    # is the one thing from there they are told of whoever they follow.
    unheard = (
        is_suspended(actor_id) if kind == Notification.REQUEST else unheard_by(own_actor, actor_id)
    )
    if (own_actor is not None and kept_from(own_actor, actor_id)) or unheard:
        return None

    now = timezone.now()
    group_key, opened_at = _group(recipient, kind, object_id, now)
    with transaction.atomic():
        row, made = Notification.objects.get_or_create(
            recipient=recipient,
            ap_id=ap_id,
            defaults={
                "kind": kind,
                "actor_id": actor_id,
                "actor_name": actor.get("name") or "",
                "actor_handle": actor.get("handle") or "",
                "actor_avatar_url": linkable(actor.get("avatar"))[:200],
                "actor_url": linkable(actor.get("url"))[:255],
                "object_id": object_id[:500],
                # Checked here and not at each of the half-dozen callers: one of
                # them is handed an address a stranger's server wrote.
                "subject_url": linkable(subject_url)[:500],
                "subject_text": subject_text[:200],
                "group_key": group_key,
                "group_opened_at": opened_at,
            },
        )
    if made:
        log_evt("notification.raised", kind=kind, object_id=object_id, actor=actor_id)
        _wake_devices(row.pk)
    return row if made else None


def _wake_devices(notification_id: int) -> None:
    """Tell whatever devices asked to be told, once the row is really there.

    On commit and not now: half the callers are inside a transaction of their
    own, and a delivery that rolls back would otherwise already have rung a
    phone about something that never happened. Inside ``if made`` for the same
    reason it exists — a redelivered activity must not ring twice.
    """
    from .tasks import wake_devices

    transaction.on_commit(lambda: wake_devices(notification_id))


# --- The half-dozen moments --------------------------------------------------


def _between(actor: dict, verb: str, user) -> str:
    """Name a thing that happens between two accounts, by the pair it happens to.

    Not by the activity that carried it. Following somebody, unfollowing them
    and following them again would otherwise be three lines on their page —
    which is to say a way of ringing their bell all afternoon.
    """
    mine = getattr(getattr(user, "fediactor", None), "actor_id", "") or ""
    return f"{actor.get('actor_id', '')}#{verb}/{mine}"


def followed(user, actor: dict) -> Notification | None:
    """Somebody started following ``user``."""
    return notify(
        user,
        kind=Notification.FOLLOW,
        ap_id=_between(actor, "follows", user),
        actor=actor,
        subject_url=actor.get("url") or "",
    )


def follow_requested(user: AbstractBaseUser, actor: dict) -> Notification | None:
    """Somebody asked to follow ``user``, who approves their followers."""
    return notify(
        user,
        kind=Notification.REQUEST,
        ap_id=_between(actor, "requests", user),
        actor=actor,
        subject_url=actor.get("url") or "",
    )


def forget_request(user: AbstractBaseUser, actor_id: str) -> int:
    """Drop the line asking ``user`` to answer a request, once it is answered or withdrawn."""
    return forget_event(_between({"actor_id": actor_id}, "requests", user))


def follow_accepted(user, actor: dict) -> Notification | None:
    """A request ``user`` sent has been answered."""
    return notify(
        user,
        kind=Notification.ACCEPT,
        ap_id=_between(actor, "accepts", user),
        actor=actor,
        subject_url=actor.get("url") or "",
    )


# The verb a reaction travels as, and the kind of line it raises here. Both roads
# in — a peer's Like off the inbox, and one of ours put on from a page — name it
# the way ActivityStreams does, so the translation happens once, here.
KIND_OF_REACTION = {"Like": Notification.LIKE, "Announce": Notification.BOOST}


def reacted(ap_type: str, note_id: str, actor: dict, ap_id: str) -> Notification | None:
    """A post of ours was liked or passed on.

    Whose post it is comes from the activity that published it, which is the
    only place that knows: a note IRI says which server holds it and nothing
    about who wrote it.
    """
    kind = KIND_OF_REACTION.get(ap_type)
    activity = local_note_activity(note_id) if kind else None
    if activity is None:
        return None
    obj = activity.payload.get("object") if isinstance(activity.payload, dict) else None
    text, url = subject_of(obj if isinstance(obj, dict) else {})
    return notify(
        getattr(activity.actor, "user", None),
        kind=kind,
        ap_id=ap_id,
        actor=actor,
        object_id=note_id,
        subject_url=url or note_id,
        subject_text=text,
    )


def replied(reply, actor: dict) -> list[Notification]:
    """An answer was written. Tells whoever it answers, and whoever's thread it is.

    Two people, when the answer is an answer to an answer: the person spoken to,
    and the person whose post the whole conversation hangs under. They are told
    about different things — one about their answer, one about their post — so
    the two lines group separately and neither of them says "somebody replied
    to something".

    Only when it is theirs to read. An answer for its author's followers, or one
    naming somebody else, reached this server for whoever it was written for —
    and the line carries a piece of it, on the page and in a push.
    """
    answered = reply.parent_reply.author_actor_id if reply.parent_reply_id else ""
    owner_activity = local_note_activity(reply.parent_note_id)
    owner_actor_id = getattr(owner_activity.actor, "actor_id", "") if owner_activity else ""
    if not answered:
        answered = owner_actor_id

    text = excerpt(reply.content_html)
    raised = []
    told = set()
    for actor_id, about in ((answered, reply.in_reply_to), (owner_actor_id, reply.parent_note_id)):
        if not actor_id or actor_id in told:
            continue
        told.add(actor_id)
        user = user_behind(actor_id)
        if (
            not FediReply.objects.readable_by(getattr(user, "fediactor", None))
            .filter(pk=reply.pk)
            .exists()
        ):
            continue
        row = notify(
            user,
            kind=Notification.REPLY,
            ap_id=reply.ap_id,
            actor=actor,
            object_id=about or reply.parent_note_id,
            subject_url=reply.ap_id,
            subject_text=text,
        )
        if row is not None:
            raised.append(row)
    return raised


def mentioned(user, actor: dict, note: dict) -> Notification | None:
    """A peer named ``user`` in something that answers nothing of ours.

    The line keeps a piece of it and the address it was written at; the note
    itself is kept by the inbox (see :mod:`fedi.services.mentions`), and the
    line opens on its page here when it is.
    """
    note = note if isinstance(note, dict) else {}
    note_id = note.get("id") or ""
    origin = note.get("url")
    return notify(
        user,
        kind=Notification.MENTION,
        ap_id=note_id,
        actor=actor,
        object_id=note_id,
        subject_url=(origin if isinstance(origin, str) and origin else note_id),
        subject_text=excerpt(note.get("content")),
    )


# --- What the moderators tell a member ----------------------------------------


def tell_member(recipient, *, kind: str, key: str, url: str, detail: str = "") -> bool:
    """Tell a member of this server something the server itself has to say.

    ``key`` names the event once and for all (``decision:12``): told twice, it
    is one notification. ``detail`` is a short code the line is drawn from in
    the reader's language when it is read, never words fixed in the language of
    whoever caused it. Each event is a pile of its own. Returns whether a row
    was made.
    """
    if kind not in TOLD_BY_THE_SERVER:
        raise ValueError(kind)
    now = timezone.now()
    row, made = Notification.objects.get_or_create(
        recipient=recipient,
        ap_id=f"moviebuff:{key}",
        defaults={
            "kind": kind,
            "object_id": f"moviebuff:{key}",
            "subject_url": url,
            "subject_text": detail[:200],
            "group_key": f"{kind}:{key}:{uuid4().hex}",
            "group_opened_at": now,
        },
    )
    if made:
        log_evt("notification.told", kind=kind)
        _wake_devices(row.pk)
    return made


# --- What the staff is alerted to ---------------------------------------------


def _alert_group(recipient, kind: str, now) -> tuple[str, object]:
    """Return the pile an alert joins: this kind's, while it is under the window.

    By kind alone, unlike everything else here, which piles by what it is
    about: three sign-ups in an afternoon are one line naming three people,
    since each alert is about something different and the queue is the place
    they are answered.
    """
    latest = (
        Notification.objects.filter(recipient=recipient, kind=kind)
        .order_by("-created_at", "-pk")
        .only("group_key", "group_opened_at")
        .first()
    )
    if latest is not None and now - latest.group_opened_at < GROUP_WINDOW:
        return latest.group_key, latest.group_opened_at
    return f"{kind}::{uuid4().hex}", now


def alert_address(key: str) -> str:
    """Return what an alert about ``key`` is filed under, the same for every recipient."""
    return f"moviebuff:alert:{key}"


def alert_staff(
    recipients, *, kind: str, key: str, url: str, who: dict | None = None, detail: str = ""
) -> int:
    """Alert each of ``recipients`` who has not switched this kind off. Returns how many.

    ``recipients`` are the members of the staff whose role may deal with it,
    settled by the moderation app, which owns roles. ``key`` names what it is
    about once and for all (``report:12``): alerted twice, it is one line each,
    and the staff dealing with it later finds every line by it
    (:func:`alert_handled`). ``who`` names whom it concerns as a line names
    whoever acted, and is never filtered by the recipient's mutes or blocks: a
    moderator has to hear of an account they would rather not.
    """
    switch = ALERT_SWITCH_FOR.get(kind)
    if switch is None:
        raise ValueError(kind)
    who = who or {}
    address = alert_address(key)
    now = timezone.now()
    made_any = 0
    for recipient in recipients:
        profile = getattr(recipient, "userprofile", None)
        if profile is None or not alerts_wanted(profile, kind, detail):
            continue
        group_key, opened_at = _alert_group(recipient, kind, now)
        row, made = Notification.objects.get_or_create(
            recipient=recipient,
            ap_id=address,
            defaults={
                "kind": kind,
                "actor_name": (who.get("name") or "")[:255],
                "actor_handle": (who.get("handle") or "")[:255],
                "actor_avatar_url": linkable(who.get("avatar"))[:200],
                "object_id": address[:500],
                "subject_url": linkable(url)[:500],
                "subject_text": detail[:200],
                "group_key": group_key,
                "group_opened_at": opened_at,
            },
        )
        if made:
            made_any += 1
            _wake_devices(row.pk)
    if made_any:
        log_evt("notification.alerted", kind=kind, recipients=made_any)
    return made_any


def alert_handled(key: str, *, by=None) -> int:
    """Say on every alert about ``key`` that it has been dealt with, and by whom.

    ``by`` is left out for a problem that went away of itself. Only the first
    answer is kept: a report closed twice was dealt with by whoever closed it
    first.
    """
    return Notification.objects.filter(
        object_id=alert_address(key), handled_at__isnull=True
    ).update(
        handled_at=timezone.now(),
        handled_by=by,
        handled_by_label=by.get_username() if by is not None else "",
    )


# How long an alert somebody dealt with stays on the list, saying who did, before
# it goes. One that waits stays until somebody deals with it.
HANDLED_ALERTS_KEPT = timedelta(days=7)


def forget_handled_alerts(*, now=None) -> int:
    """Drop the alerts dealt with longer ago than :data:`HANDLED_ALERTS_KEPT`. Returns how many.

    A new member is news and nothing to deal with: told, it goes as long after.
    """
    cutoff = (now or timezone.now()) - HANDLED_ALERTS_KEPT
    removed, _ = Notification.objects.filter(
        Q(handled_at__lt=cutoff)
        | Q(kind=Notification.ALERT_JOINED, created_at__lt=cutoff, handled_at__isnull=True),
        kind__in=ALERT_KINDS,
    ).delete()
    if removed:
        log_evt("notification.alerts_forgotten", count=removed)
    return removed


def alert_renewed(key: str) -> int:
    """Forget the alerts about ``key`` already dealt with, for it to be alerted afresh.

    For what comes back after it was answered — a held note edited and held
    again — which is news, and would otherwise find its old line, answered.
    """
    removed, _ = Notification.objects.filter(
        object_id=alert_address(key), handled_at__isnull=False
    ).delete()
    return removed


def alert_reopened(key: str) -> int:
    """Take back that an alert about ``key`` was dealt with: it waits again."""
    return Notification.objects.filter(object_id=alert_address(key)).update(
        handled_at=None, handled_by=None, handled_by_label=""
    )


# --- Reading one -------------------------------------------------------------


def notification_opened(*, user, pk: int) -> Notification | None:
    """Mark one of ``user``'s notifications read, and return it; ``None`` if it is not theirs."""
    row = Notification.objects.filter(pk=pk, recipient=user).select_related("recipient").first()
    if row is not None and row.read_at is None:
        row.read_at = timezone.now()
        Notification.objects.filter(pk=row.pk).update(read_at=row.read_at)
    return row


# --- Taking one back ---------------------------------------------------------


def forget_event(ap_id: str, *, by: str = "") -> int:
    """Drop what an activity raised, because the activity has been taken back.

    ``by`` narrows it to what one account raised, and is how a caller acting on
    a peer's word says whose word it is: a signed ``Delete`` proves who sent it
    and nothing about what they are entitled to delete. Left out where the
    caller has already established that — a member taking back their own like
    or boost, a reply whose author has been checked.
    """
    if not ap_id:
        return 0
    rows = Notification.objects.filter(ap_id=ap_id)
    if by:
        rows = rows.filter(actor_id=by)
    removed, _ = rows.delete()
    return removed


def forget_actor(actor_id: str) -> int:
    """Drop everything an account did, because the account is gone.

    Their name and picture are copied onto every line they raised, so a peer
    whose server says they no longer exist would otherwise go on being shown
    here for as long as the lines stand.
    """
    if not actor_id:
        return 0
    removed, _ = Notification.objects.filter(actor_id=actor_id).delete()
    return removed


def forget_actor_for(user, actor_id: str) -> int:
    """Drop what an account raised for one member, who has just blocked it."""
    if user is None or not actor_id:
        return 0
    removed, _ = Notification.objects.filter(recipient=user, actor_id=actor_id).delete()
    return removed


def forget_post(object_id: str, *, by: str = "") -> int:
    """Drop everything said about a post that no longer exists.

    A line pointing at a deleted post is a line whose only offer is a 404.
    Follows are untouched: they are about a person, and the person is still
    there. ``by`` narrows it as it does above.
    """
    if not object_id:
        return 0
    rows = Notification.objects.filter(object_id=object_id)
    if by:
        rows = rows.filter(actor_id=by)
    removed, _ = rows.delete()
    return removed
