"""Raising a notification, and taking one back.

Nothing else writes the table; nothing here fetches: rows copy from the actor document in hand.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from django.contrib.auth.base_user import AbstractBaseUser
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.html import escape

from fedi.cards import local_author, note_movie, remote_author
from fedi.models import FediActor, FediReply, note_spellings
from fedi.services.blocks import kept_from
from fedi.services.domains import is_suspended, unheard_by
from fedi.services.pieces import list_envelope_in
from fedi.services.profiles import icon_url
from fedi.services.replies import local_note_activity
from fedi.services.spam import quoted_text
from fedi.services.tv import tv_reference
from fedi.utils import actor_spellings, address_in, same_actor
from fedi.utils_remote import account_name, is_local_iri
from moviebuff.logs import log_evt

from .alerts import ALERT_KINDS
from .alerts import SWITCH_FOR as ALERT_SWITCH_FOR
from .alerts import wants as alerts_wanted
from .models import GROUP_WINDOW_HOURS, Notification
from .told import TOLD_BY_THE_SERVER

GROUP_WINDOW = timedelta(hours=GROUP_WINDOW_HOURS)

# How much of an answer a line shows: not enough for a peer to write prose into a sidebar.
EXCERPT_CHARS = 160


# What a line may lead to. A mention carries the address its author wrote: an ``href`` a stranger
# chose is a script unless the scheme is read; "//elsewhere" is no path of ours.
_LINKABLE = ("https://", "http://")


def _text(value, *, limit: int = 500) -> str:
    return value[:limit] if isinstance(value, str) else ""


def local_brief(user) -> dict:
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

    A peer's text: stored as text, escaped where drawn, cut to the column's width.
    """
    document = document if isinstance(document, dict) else {}
    # Read as text or not at all: a number where a name goes must not stop an inbox worker.
    actor_id = _text(document.get("id"))
    name = _text(document.get("name"), limit=255) or _text(
        document.get("preferredUsername"), limit=255
    )
    return {
        # A name no address here can hold has no handle and no page; the line still says who.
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
    if not actor_id:
        return None
    row = FediActor.objects.filter(actor_id=actor_id).select_related("user").first()
    return row.user if row else None


def linkable(url) -> str:
    """Return an address only if it is one a reader may safely be sent to."""
    if not isinstance(url, str) or not url:
        return ""
    if url.startswith(_LINKABLE):
        return url
    return url if url.startswith("/") and not url.startswith("//") else ""


def excerpt(html: str | None) -> str:
    """Return the first line of a post as plain text, entities read once (no ``it&#x27;s``)."""
    text = quoted_text(html)
    return text if len(text) <= EXCERPT_CHARS else text[: EXCERPT_CHARS - 1].rstrip() + "…"


def subject_of(obj: dict) -> tuple[str, str]:
    """Return what a note is about and where it is read, without resolving it.

    Read off the note's ``tag``, never a lookup or fetch (a like runs in a request).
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


def _group(recipient, kind: str, object_id: str, now) -> tuple[str, object]:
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

    Not written for no key, a self-action, a block or mute, or a server kept away (``unheard_by``).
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
    # A request from a limited server is held for the member to answer: all they hear from there.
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
                # Checked here: one caller is handed an address a stranger's server wrote.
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

    On commit: a rollback must not ring a phone; ``if made``: a redelivery must not ring twice.
    """
    from .tasks import wake_devices

    transaction.on_commit(lambda: wake_devices(notification_id))


def _between(actor: dict, verb: str, user) -> str:
    """Name a thing that happens between two accounts, by the pair it happens to.

    Not by the activity: follow, unfollow, follow again would be three lines, a way to ring a bell.
    """
    mine = getattr(getattr(user, "fediactor", None), "actor_id", "") or ""
    return f"{actor.get('actor_id', '')}#{verb}/{mine}"


def followed(user, actor: dict) -> Notification | None:
    return notify(
        user,
        kind=Notification.FOLLOW,
        ap_id=_between(actor, "follows", user),
        actor=actor,
        subject_url=actor.get("url") or "",
    )


def follow_requested(user: AbstractBaseUser, actor: dict) -> Notification | None:
    return notify(
        user,
        kind=Notification.REQUEST,
        ap_id=_between(actor, "requests", user),
        actor=actor,
        subject_url=actor.get("url") or "",
    )


def forget_request(user: AbstractBaseUser, actor_id: str) -> int:
    return forget_event(_between({"actor_id": actor_id}, "requests", user))


def follow_accepted(user, actor: dict) -> Notification | None:
    return notify(
        user,
        kind=Notification.ACCEPT,
        ap_id=_between(actor, "accepts", user),
        actor=actor,
        subject_url=actor.get("url") or "",
    )


# The verb a reaction travels as, and the line kind it raises, named as ActivityStreams does.
KIND_OF_REACTION = {"Like": Notification.LIKE, "Announce": Notification.BOOST}


def reacted(ap_type: str, note_id: str, actor: dict, ap_id: str) -> Notification | None:
    """A post of ours was liked or passed on.

    Whose post it is comes from the activity that published it: a note IRI names no author.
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

    Only when it is theirs to read: an answer for followers or naming somebody else is not.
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

    The note is kept by the inbox (:mod:`fedi.services.mentions`); the line opens on it when held.
    """
    note_id, origin, said = _mention_of(note)
    row = notify(
        user,
        kind=Notification.MENTION,
        ap_id=note_id,
        actor=actor,
        object_id=note_id,
        subject_url=origin or note_id,
        subject_text=said,
    )
    if row is None:
        reworded(user, actor, note)
    return row


def reworded(user, actor: dict, note: dict) -> None:
    """Say the words of an edited note on the line naming ``user``, ringing nothing.

    Only the line ``actor`` raised: a note's address proves nothing of who sent its edit.
    """
    note_id, _origin, said = _mention_of(note)
    author = (actor or {}).get("actor_id") or ""
    if user is None or not note_id or not author:
        return
    _mentions_of(user, note_id).filter(actor_id__in=actor_spellings(author)).exclude(
        subject_text=said[:200]
    ).update(subject_text=said[:200])


def _mention_of(note) -> tuple[str, str, str]:
    """A note's address as a line keeps it, where it is read, and the words the line shows."""
    note = note if isinstance(note, dict) else {}
    # Spelled as the answer it may also be is stored, so one note raises one line.
    written_as = note.get("id")
    note_id = address_in(written_as) or (written_as if isinstance(written_as, str) else "")
    origin = note.get("url")
    # One of our entries says its words without the sentence about the title, which the line
    # shows already; a peer's ``review`` is not what the spam screen read.
    words = note.get("review") if is_local_iri(note_id) else None
    warning = note.get("summary") if note.get("sensitive") else None
    if isinstance(warning, str) and warning.strip():
        # Behind its warning, as its page keeps it.
        words = warning
    said = excerpt(
        escape(words) if isinstance(words, str) and words.strip() else note.get("content")
    )
    return note_id, origin if isinstance(origin, str) else "", said


def unmentioned(user, note_id: str) -> None:
    """Take back the line saying ``user`` was named in ``note_id``: an edit stopped naming them."""
    if user is not None and note_id:
        _mentions_of(user, note_id).delete()


def _mentions_of(user, note_id: str):
    return Notification.objects.filter(
        recipient=user, kind=Notification.MENTION, ap_id=address_in(note_id) or note_id
    )


def tell_member(recipient, *, kind: str, key: str, url: str, detail: str = "") -> bool:
    """Tell a member of this server something the server itself has to say.

    ``key`` names the event once (``decision:12``); ``detail`` is a code drawn in reader's language.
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


def _alert_group(recipient, kind: str, now) -> tuple[str, object]:
    """Return the pile an alert joins: this kind's, while it is under the window.

    By kind alone, not by subject: three sign-ups in an afternoon are one line naming three people.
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
    return f"moviebuff:alert:{key}"


def alert_staff(
    recipients, *, kind: str, key: str, url: str, who: dict | None = None, detail: str = ""
) -> int:
    """Alert each of ``recipients`` who has not switched this kind off. Returns how many.

    ``key`` names the subject (``report:12``), for :func:`alert_handled`; ``who`` skips mutes.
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

    ``by`` is left out for a problem that went away of itself. Only the first answer is kept.
    """
    return Notification.objects.filter(
        object_id=alert_address(key), handled_at__isnull=True
    ).update(
        handled_at=timezone.now(),
        handled_by=by,
        handled_by_label=by.get_username() if by is not None else "",
    )


# How long an alert dealt with stays on the list, saying who did; one that waits stays.
HANDLED_ALERTS_KEPT = timedelta(days=7)


def forget_handled_alerts(*, now=None) -> int:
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
    """Forget the alerts about ``key`` dealt with, so it is alerted afresh (a held note edited)."""
    removed, _ = Notification.objects.filter(
        object_id=alert_address(key), handled_at__isnull=False
    ).delete()
    return removed


def alert_reopened(key: str) -> int:
    return Notification.objects.filter(object_id=alert_address(key)).update(
        handled_at=None, handled_by=None, handled_by_label=""
    )


def notification_opened(*, user, pk: int) -> Notification | None:
    row = Notification.objects.filter(pk=pk, recipient=user).select_related("recipient").first()
    if row is not None and row.read_at is None:
        row.read_at = timezone.now()
        Notification.objects.filter(pk=row.pk).update(read_at=row.read_at)
    return row


def forget_event(ap_id: str, *, by: str = "") -> int:
    """Drop what an activity raised, because the activity has been taken back.

    ``by`` narrows it to one account: a signed ``Delete`` proves the sender, not their rights.
    """
    if not ap_id:
        return 0
    rows = Notification.objects.filter(ap_id=ap_id)
    if by:
        rows = rows.filter(actor_id__in=actor_spellings(by))
    removed, _ = rows.delete()
    return removed


def forget_actor(actor_id: str) -> int:
    """Drop everything an account did, because the account is gone.

    Names and pictures are copied onto each line, so a peer gone from its server would keep showing.
    """
    if not actor_id:
        return 0
    removed, _ = Notification.objects.filter(actor_id__in=actor_spellings(actor_id)).delete()
    return removed


def forget_actor_for(user, actor_id: str) -> int:
    if user is None or not actor_id:
        return 0
    removed, _ = Notification.objects.filter(recipient=user, actor_id=actor_id).delete()
    return removed


def forget_post(object_id: str, *, by: str = "") -> int:
    """Drop everything said about a deleted post; follows stay. ``by`` narrows it."""
    if not object_id:
        return 0
    rows = Notification.objects.filter(object_id__in=note_spellings(object_id))
    if by:
        rows = rows.filter(actor_id__in=actor_spellings(by))
    removed, _ = rows.delete()
    return removed
