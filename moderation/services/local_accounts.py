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

from fedi.services.notes import withdraw_note
from fedi.services.replies import withdraw_reply
from fedi.utils import absolute_url
from lists.services import list_delete
from moviebuff.mail import send_later
from moviebuff.shelf_rows import retract
from movies.publishing import viewing_taken_back, watchlist_line_taken_back
from notifications.models import Notification
from notifications.services import tell_member
from tv.models import TvWatch, TvWatchSession
from tv.services.notes import standing_taken_back
from tv.services.notes import watchlist_line_taken_back as series_line_taken_back
from tv.services.progress import clear_progress, recompute_progress
from tv.services.publishing import watch_taken_back
from tv.services.run_notes import taken_down
from tv.services.watchlist import clear_watchlist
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
    actor_id_of,
    entries_named,
    entry_description,
    entry_label,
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


def _withdraw_run(user, run: TvWatchSession) -> None:
    """Take every episode of a run back, and the one post that told of them."""
    ticks = list(TvWatch.all_viewings.filter(session=run))
    subjects = [tick.subject for tick in ticks]
    for tick in ticks:
        watch_taken_back(tick, destroyed=retract(tick, forget=True))
    for subject in subjects:
        recompute_progress(user, subject)
    if not taken_down(run):
        withdraw_note(user, run.activity, run.ap_object_id)
    TvWatchSession.objects.filter(pk=run.pk).delete()


def _withdraw(user, kind: str, entry) -> None:
    """Take ``entry`` down as its member deleting it for good would, so its post is withdrawn."""
    if kind == "film":
        viewing_taken_back(entry, destroyed=retract(entry, forget=True))
    elif kind == "film_watchlist":
        watchlist_line_taken_back(entry, destroyed=retract(entry, forget=True))
    elif kind == "show_viewing":
        subject = entry.subject
        watch_taken_back(entry, destroyed=retract(entry, forget=True))
        recompute_progress(user, subject)
    elif kind in ("show_watchlist", "show_standing"):
        if entry.removed_at is not None:
            destroyed = retract(entry, forget=True)
            if kind == "show_watchlist":
                series_line_taken_back(entry, destroyed=destroyed)
            else:
                standing_taken_back(entry, destroyed=destroyed)
        elif kind == "show_watchlist":
            clear_watchlist(user, entry.subject, forget=True)
        else:
            clear_progress(user, entry.subject, forget=True)
    elif kind == "show_run":
        _withdraw_run(user, entry)
    elif kind == "list":
        list_delete(lst=entry)
    elif kind == "answer":
        withdraw_reply(user.fediactor, entry)
    else:
        raise ValueError(kind)


def _removed(*, by, user, kind, entry, reason, rules, report) -> AccountDecision:
    described = entry_description(kind, entry)
    _withdraw(user, kind, entry)
    return decide(
        by=by,
        user=user,
        kind=DecisionKind.REMOVE,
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
) -> AccountDecision:
    """Remove one entry of the member, and tell them which."""
    _may_act(by, user)
    return _removed(
        by=by, user=user, kind=kind, entry=entry, reason=reason, rules=rules, report=report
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
        _removed(
            by=by, user=user, kind=kind, entry=entry, reason=reason, rules=rules, report=report
        )
        gone += 1
    return gone
