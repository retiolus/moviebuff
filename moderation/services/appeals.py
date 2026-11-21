"""A member's appeal against a decision, and the moderators' answer.

Accepting applies the inverse of what the decision did: a restriction that still
stands is lifted, a warning or a removal is only marked overturned (nothing is
restored of a removed entry: the member may post it again). A restriction a later
decision set is not the appealed one's to lift: it stays, and the member is told so.
Turning down changes nothing. Either way the member is told, here and by e-mail.
"""

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from fedi.utils import absolute_url
from moviebuff.mail import send_later
from notifications.models import Notification
from notifications.services import alert_handled, tell_member
from users.models import Restriction, UserProfile, get_or_create_profile
from users.services_restrictions import lift

from ..models import (
    AccountDecision,
    Appeal,
    AppealState,
    Capability,
    DecisionKind,
    ModerationAction,
)
from ..selectors_appeals import appeal_refusal
from .alerts import alert_appeal, appeal_key
from .local_accounts import RESTRICTION_OF, decide, may_act_on, member_ref
from .log import record


class AppealRefused(Exception):
    """The appeal cannot be made; the message is one of ``selectors_appeals``' codes."""


@transaction.atomic
def appeal_make(*, user, decision_id: int, text: str) -> Appeal:
    """Write the member's one appeal against one of their own decisions."""
    decision = (
        AccountDecision.objects.select_for_update(of=("self",))
        .filter(pk=decision_id, member=user)
        .first()
    )
    if decision is None:
        raise AppealRefused("not_yours")
    refusal = appeal_refusal(decision)
    if refusal:
        raise AppealRefused(refusal)
    appeal = Appeal(decision=decision, text=text.strip())
    appeal.full_clean(exclude=["decision"])
    appeal.save()
    alert_appeal(appeal)
    return appeal


def may_answer(by, appeal: Appeal) -> bool:
    """Whether ``by`` may answer ``appeal``: not about themselves, not against their own
    decision, and not about somebody they may not act on."""
    decision = appeal.decision
    member = decision.member
    if member is None or decision.by_id == by.pk:
        return False
    return may_act_on(by, member, Capability.MANAGE_APPEALS)


# What a moderator may have decided since, which a restriction on the account would come from.
SETS_THE_RESTRICTION = (*RESTRICTION_OF, DecisionKind.LIFT)
KEPT_BACK = (Restriction.LIMITED, Restriction.FROZEN, Restriction.SUSPENDED)


def _overturn(decision: AccountDecision, *, by) -> bool:
    """Undo what the decision did, as far as it can be: see the module docstring.

    Returns whether a restriction a later decision set stays on the account. Read
    under the profile's lock, which a moderator deciding meanwhile takes too.
    """
    member = decision.member
    held = (
        UserProfile.objects.select_for_update().get(pk=get_or_create_profile(member).pk).restriction
    )
    superseded = AccountDecision.objects.filter(
        member=member, pk__gt=decision.pk, kind__in=SETS_THE_RESTRICTION
    ).exists()
    wanted = RESTRICTION_OF.get(decision.kind)
    if wanted is not None and not superseded and lift(member, only=wanted):
        with translation.override(get_or_create_profile(member).language or settings.LANGUAGE_CODE):
            reason = _("Your appeal was accepted.")
        decide(by=by, user=member, kind=DecisionKind.LIFT, reason=reason, rules=())
    decision.overturned_at = timezone.now()
    decision.save(update_fields=["overturned_at"])
    return wanted is not None and superseded and held in KEPT_BACK


@transaction.atomic
def appeal_answer(*, by, appeal: Appeal, accept: bool, answer: str = "") -> Appeal:
    """Answer a waiting appeal, undoing the decision if accepted, and tell the member.

    ``PermissionDenied`` when ``by`` may not answer it; :class:`AppealRefused`
    when somebody answered first. The appeal returned carries ``restriction_kept``:
    whether a restriction a later decision set stays on the account.
    """
    appeal = (
        Appeal.objects.select_for_update(of=("self",))
        .select_related("decision", "decision__member")
        .get(pk=appeal.pk)
    )
    if not may_answer(by, appeal):
        raise PermissionDenied
    if appeal.state != AppealState.PENDING:
        raise AppealRefused("answered")
    decision = appeal.decision
    appeal.restriction_kept = _overturn(decision, by=by) if accept else False
    appeal.state = AppealState.ACCEPTED if accept else AppealState.REJECTED
    appeal.answered_at = timezone.now()
    appeal.answered_by = by
    appeal.answered_by_label = by.get_username()
    appeal.answer = answer.strip()
    appeal.save(
        update_fields=["state", "answered_at", "answered_by", "answered_by_label", "answer"]
    )
    member = decision.member
    record(
        by=by,
        kind=(
            ModerationAction.Kind.APPEAL_ACCEPTED
            if accept
            else ModerationAction.Kind.APPEAL_REJECTED
        ),
        target_label=member.get_username(),
        target_ref=member_ref(member),
        data={"decision": decision.pk, "kind": decision.kind},
    )
    alert_handled(appeal_key(appeal), by=by)
    _tell(appeal, member)
    return appeal


def _tell(appeal: Appeal, member) -> None:
    from ..selectors import instance_info

    key = f"appeal:{appeal.pk}"
    state = appeal.state
    url = reverse("account_standing")
    transaction.on_commit(
        lambda: tell_member(member, kind=Notification.APPEAL, key=key, url=url, detail=state)
    )
    send_later(
        to=member.email,
        template="moderation/mail/appeal_answered",
        context={
            "appeal": appeal,
            "decision": appeal.decision,
            "accepted": appeal.state == AppealState.ACCEPTED,
            "kept": appeal.restriction_kept,
            "removal": appeal.decision.kind in (DecisionKind.REMOVE, DecisionKind.REVIEW),
            "link": absolute_url(url),
            "server": settings.ACTIVITYPUB_DOMAIN.removeprefix("https://"),
            "info": instance_info(),
        },
        language=get_or_create_profile(member).language,
        purpose=f"appeal.{state}",
    )
