"""What the staff decides about members of this server, each decision told to the member and logged.

Every sanction is a decision: a row the member reads (:class:`AccountDecision`),
a line the staff reads (:class:`ModerationAction`) and, when the server can send
e-mail, a letter. The state a decision sets lives on the member's profile
(``users.services_restrictions``); this module is the only writer of both.
"""

from collections.abc import Iterable
from datetime import datetime

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from fedi.services.entry_notes import may_deliver, take_down_for_good
from fedi.services.notes import tell_who_reacted
from fedi.services.replies import withdraw_reply
from fedi.utils import absolute_url
from lists.services import list_delete
from moviebuff.mail import send_later
from movies.models import Watched, Watchlist
from movies.publishing import publish_viewing
from notifications.models import Notification
from notifications.services import tell_member
from tv.models import TvProgress, TvWatch, TvWatchlist, TvWatchSession
from tv.services.notes import said
from tv.services.publishing import watch_written
from users.models import (
    HIDDEN_RESTRICTIONS,
    SUSPENSION_GRACE,
    Restriction,
    UserProfile,
    get_or_create_profile,
)
from users.services import erase_account
from users.services_restrictions import MemberIsLeaving, lift, restrict

from ..access import can, position_of
from ..models import (
    AccountDecision,
    AccountNote,
    Appeal,
    AppealState,
    Capability,
    DecisionKind,
    ModerationAction,
    ServerRule,
)
from ..selectors_members import (
    REVIEWED,
    actor_id_of,
    entries_named,
    entry_description,
    entry_label,
    removable,
    restriction_of,
)
from .accounts import two_factor_off
from .log import record
from .reports import cited

RESTRICTION_OF = {
    DecisionKind.LIMIT: Restriction.LIMITED,
    DecisionKind.FREEZE: Restriction.FROZEN,
    DecisionKind.SUSPEND: Restriction.SUSPENDED,
}
LOG_KIND_OF = {
    DecisionKind.WARN: ModerationAction.Kind.ACCOUNT_WARNED,
    DecisionKind.LIMIT: ModerationAction.Kind.ACCOUNT_LIMITED,
    DecisionKind.FREEZE: ModerationAction.Kind.ACCOUNT_FROZEN,
    DecisionKind.SUSPEND: ModerationAction.Kind.ACCOUNT_SUSPENDED,
    DecisionKind.LIFT: ModerationAction.Kind.ACCOUNT_UNBLOCKED,
    DecisionKind.REMOVE: ModerationAction.Kind.ENTRY_REMOVED,
    DecisionKind.REVIEW: ModerationAction.Kind.REVIEW_REMOVED,
}


class EraseRefused(Exception):
    """Only a suspended account, or one its member is leaving, is erased by hand."""


class MemberLeaving(Exception):
    """The member asked for their account to be erased: only they may call it off.

    No decision but a warning is taken about them meanwhile, since any would
    either undo what they asked or put back in sight an account they took out of it.
    """


def may_act_on(by, user, capability: str = Capability.MANAGE_USERS) -> bool:
    """Whether ``by`` may decide about ``user``: not themselves, not a superuser, not their equal.

    Anyone holding a role at or above ``by``'s own is out of reach, which is what
    keeps two moderators from sanctioning each other.
    """
    if not can(by, capability) or by.pk == user.pk or user.is_superuser:
        return False
    return not (position_of(user) and position_of(user) >= position_of(by))


def _may_act(by, user, capability: str = Capability.MANAGE_USERS) -> None:
    if not may_act_on(by, user, capability):
        raise PermissionDenied


def still_hidden(user, *, ended_by: datetime | None = None) -> str:
    """Hold the member's profile and return the suspension or leaving it still carries, or ``""``.

    With ``ended_by``, it must also have run out by then. An erasure cannot be
    undone, so it reads the row under the lock a lift takes: one that committed a
    moment ago is seen, not erased over.
    """
    held = UserProfile.objects.select_for_update().filter(
        user=user, restriction__in=HIDDEN_RESTRICTIONS
    )
    if ended_by is not None:
        held = held.filter(restriction_ends_at__lte=ended_by)
    return held.values_list("restriction", flat=True).first() or ""


def erase(user) -> None:
    """Erase the account, and the appeals of it still waiting for an answer.

    Those are deleted rather than turned down: no moderator answered them, the member
    can no longer be told, and what they wrote goes with the rest of their account.
    """
    Appeal.objects.filter(decision__member=user, state=AppealState.PENDING).delete()
    erase_account(user)


def member_ref(user) -> str:
    return f"user:{user.pk}"


def decide(
    *,
    by,
    user,
    kind: str,
    reason: str,
    rules: Iterable[ServerRule],
    ends_at: datetime | None = None,
    entry: dict | None = None,
    report=None,
) -> AccountDecision:
    """Write the decision, its line in the log, and what tells the member of it.

    ``by`` is ``None`` for what the clock decides: the line and the decision then
    name nobody.
    """
    decision = AccountDecision.objects.create(
        member=user,
        username=user.get_username(),
        kind=kind,
        reason=reason.strip(),
        rules=cited(rules),
        ends_at=ends_at,
        entry=entry or {},
        report=report,
        by=by,
        by_label=by.get_username() if by is not None else "",
    )
    data = {"decision": decision.pk}
    if by is None:
        data["automatic"] = True
    if report is not None:
        data["report"] = report.pk
    if entry:
        data["entry"] = {"kind": entry["kind"], "title": entry["title"]}
    if ends_at is not None:
        data["ends_at"] = ends_at.isoformat()
    record(
        by=by,
        kind=LOG_KIND_OF[kind],
        target_label=user.get_username(),
        target_ref=member_ref(user),
        data=data,
    )
    _tell(decision, user)
    tell_member(
        user,
        kind=Notification.DECISION,
        key=f"decision:{decision.pk}",
        url=reverse("account_standing"),
        detail=decision.kind,
    )
    return decision


def _tell(decision: AccountDecision, user) -> None:
    from ..selectors import instance_info
    from ..tasks import decision_mailed

    profile = get_or_create_profile(user)
    send_later(
        to=user.email,
        template="moderation/mail/decision",
        context={
            "decision": decision,
            "kind": decision.kind,
            "rules": decision.rules,
            "entry": decision.entry,
            "entry_label": entry_label(decision.entry.get("kind", "")),
            "link": absolute_url(reverse("account_standing")),
            "server": settings.ACTIVITYPUB_DOMAIN.removeprefix("https://"),
            "info": instance_info(),
        },
        language=profile.language,
        purpose=f"decision.{decision.kind}",
        then=decision_mailed.s(decision.pk),
    )


def mark_decision_mailed(decision_pk: int, *, sent: bool) -> None:
    """Write on a decision when the member's mail server took the letter."""
    if sent:
        AccountDecision.objects.filter(pk=decision_pk).update(mailed_at=timezone.now())


@transaction.atomic
def member_decide(
    *,
    by,
    user,
    kind: str,
    reason: str = "",
    rules: Iterable[ServerRule] = (),
    ends_at: datetime | None = None,
    report=None,
) -> AccountDecision | None:
    """Warn, limit, freeze, suspend or let back a member. ``None`` when it would change nothing.

    A suspension carries the day the account is erased, which is how long the
    member has to read why and ask for a mistake to be undone. Raises
    :class:`MemberLeaving` for anything but a warning about a member who asked
    for their account to be erased.
    """
    _may_act(by, user)
    try:
        if kind == DecisionKind.LIFT:
            if not lift(user):
                return None
            rules = ()
        elif kind == DecisionKind.SUSPEND:
            if restriction_of(user) == Restriction.SUSPENDED:
                return None
            ends_at = timezone.now() + SUSPENSION_GRACE
            restrict(user, restriction=Restriction.SUSPENDED, ends_at=ends_at)
        elif kind in RESTRICTION_OF:
            if not restrict(user, restriction=RESTRICTION_OF[kind], ends_at=ends_at):
                return None
        elif kind != DecisionKind.WARN:
            raise ValueError(kind)
    except MemberIsLeaving as leaving:
        raise MemberLeaving(user.get_username()) from leaving
    return decide(
        by=by, user=user, kind=kind, reason=reason, rules=rules, ends_at=ends_at, report=report
    )


@transaction.atomic
def member_erase(*, by, user) -> None:
    """Erase a suspended or leaving account now, rather than when its grace runs out."""
    _may_act(by, user, Capability.DELETE_USER_DATA)
    if not still_hidden(user):
        raise EraseRefused(user.get_username())
    record(
        by=by,
        kind=ModerationAction.Kind.ACCOUNT_ERASED,
        target_label=user.get_username(),
        target_ref=member_ref(user),
    )
    erase(user)


@transaction.atomic
def member_two_factor_off(*, by, user) -> bool:
    """Turn off the member's two-step sign-in. Returns whether it was on."""
    _may_act(by, user)
    return two_factor_off(by=by, user=user)


def member_note_add(*, by, user, text: str) -> AccountNote:
    """Write a note on the member for the other moderators."""
    _may_act(by, user)
    note = AccountNote(
        actor_id=actor_id_of(user), by=by, by_label=by.get_username(), text=text.strip()
    )
    note.full_clean()
    note.save()
    return note


# --- Taking an entry down ---------------------------------------------------------------


# What a removal keeps in the member's library, by the kind of entry it names.
KEPT_ENTRIES = {
    "film": Watched,
    "film_watchlist": Watchlist,
    "show_viewing": TvWatch,
    "show_watchlist": TvWatchlist,
    "show_standing": TvProgress,
    "show_run": TvWatchSession,
}


class NothingToRemove(Exception):
    """The entry has no post or review left to remove, or no review when only that was asked."""


def _review_withdrawn(user, kind: str, entry) -> None:
    """Erase a viewing's review and say so in its post, wherever that went."""
    before = said(entry) if kind == "show_viewing" else None
    entry.review, entry.spoiler = "", False
    type(entry)._base_manager.filter(pk=entry.pk).update(review="", spoiler=False)
    if entry.activity is None or entry.activity.deleted_at is not None:
        return
    if kind == "film":
        publish_viewing(entry, sent=False)
    else:
        watch_written(entry, was=before, sent=False)
    if may_deliver(user):
        tell_who_reacted(entry.activity, entry.ap_object_id)


def _withdraw(user, kind: str, entry) -> None:
    """Take ``entry``'s post down for good and erase its review; a list or an answer goes whole."""
    if kind == "list":
        list_delete(lst=entry)
    elif kind == "answer":
        withdraw_reply(user.fediactor, entry)
    elif kind in KEPT_ENTRIES:
        take_down_for_good(user, entry)
        rows = KEPT_ENTRIES[kind]._base_manager.filter(pk=entry.pk)
        if kind in REVIEWED:
            rows.update(review="", spoiler=False)
        elif kind == "show_run":
            rows.filter(closed_at__isnull=True).update(closed_at=timezone.now())
    else:
        raise ValueError(kind)


def _removed(*, by, user, kind, entry, reason, rules, report, review_only=False) -> AccountDecision:
    if kind in KEPT_ENTRIES:
        entry = KEPT_ENTRIES[kind]._base_manager.select_for_update().get(pk=entry.pk)
    if not removable(kind, entry, review_only=review_only):
        raise NothingToRemove(kind)
    described = entry_description(kind, entry)
    if review_only:
        _review_withdrawn(user, kind, entry)
    else:
        _withdraw(user, kind, entry)
    return decide(
        by=by,
        user=user,
        kind=DecisionKind.REVIEW if review_only else DecisionKind.REMOVE,
        reason=reason,
        rules=rules,
        entry=described,
        report=report,
    )


@transaction.atomic
def entry_remove(
    *,
    by,
    user,
    kind: str,
    entry,
    reason: str = "",
    rules: Iterable[ServerRule] = (),
    report=None,
    review_only: bool = False,
) -> AccountDecision:
    """Remove the post of one entry of the member, or only its review, and tell them which."""
    _may_act(by, user)
    return _removed(
        by=by,
        user=user,
        kind=kind,
        entry=entry,
        reason=reason,
        rules=rules,
        report=report,
        review_only=review_only,
    )


@transaction.atomic
def report_entries_remove(
    *, by, user, report, reason: str = "", rules: Iterable[ServerRule] = ()
) -> int:
    """Remove every entry of the member a report names. Returns how many went.

    Notes the report names that no entry of theirs stands behind are skipped.
    """
    _may_act(by, user)
    rules = list(rules)
    gone = 0
    for kind, entry in entries_named(user, report.posts):
        try:
            _removed(
                by=by, user=user, kind=kind, entry=entry, reason=reason, rules=rules, report=report
            )
        except NothingToRemove:
            continue
        gone += 1
    return gone
