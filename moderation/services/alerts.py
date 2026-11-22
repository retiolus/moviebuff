"""Who on the staff is alerted to what: whoever holds the capability to deal with it.

Other apps reach this module through signals (:mod:`moderation.receivers`); none may import it.
"""

from __future__ import annotations

import hashlib
import logging

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.urls import reverse

from fedi.models import FediInboxActivity, FediReport
from notifications.alerts import SWITCH_FOR as ALERT_SWITCH_FOR
from notifications.models import Notification
from notifications.services import alert_address, alert_handled, alert_renewed, alert_staff
from users.models import HIDDEN_RESTRICTIONS
from users.selectors_sign_ups import waiting_for_moderators

from ..access import can
from ..models import Appeal, AppealState, Capability, Role

logger = logging.getLogger(__name__)

# What each alert asks of whoever receives it.
CAPABILITY_FOR = {
    Notification.ALERT_REPORT: Capability.MANAGE_REPORTS,
    Notification.ALERT_SIGN_UP: Capability.MANAGE_SIGN_UPS,
    Notification.ALERT_APPEAL: Capability.MANAGE_APPEALS,
    # Held mentions are answered from the reports' side of the queues.
    Notification.ALERT_HELD: Capability.MANAGE_REPORTS,
    # A member nobody approved is one the staff may have to warn or limit.
    Notification.ALERT_JOINED: Capability.MANAGE_USERS,
    Notification.ALERT_HEALTH: Capability.VIEW_DEVOPS,
    # Upgrading is the business of whoever runs the server; superusers are among them.
    Notification.ALERT_RELEASE: Capability.MANAGE_SETTINGS,
}


def holders_of(capability: str) -> list:
    """Return the active members holding ``capability``: superusers and every role carrying it.

    Read in Python off each role, where ``ADMINISTRATOR`` is already expanded.
    """
    roles = [role.pk for role in Role.objects.all() if capability in role.capabilities()]
    return list(
        get_user_model()
        .objects.filter(Q(is_superuser=True) | Q(staff_membership__role__in=roles), is_active=True)
        # Suspended, or leaving: nobody to reach, and nothing they may do.
        .exclude(userprofile__restriction__in=HIDDEN_RESTRICTIONS)
        .select_related("userprofile")
        .distinct()
        .order_by("pk")
    )


def alert_switches_for(user) -> frozenset[str]:
    """Return the switches of the alerts ``user``'s role may receive, for Settings to draw."""
    return frozenset(
        ALERT_SWITCH_FOR[kind]
        for kind, capability in CAPABILITY_FOR.items()
        if can(user, capability)
    )


def alert(
    kind: str, *, key: str, url: str, who=None, detail: str = "", unless=None, renew=False
) -> int:
    """Alert whoever on the staff may deal with ``kind``; return how many were told.

    ``unless`` excludes whoever it is true of; ``renew`` re-alerts about something that came back.
    """
    try:
        # A savepoint of its own: the report, sign-up or delivery that raised it must go through
        # whether or not staff hears.
        with transaction.atomic():
            if renew:
                alert_renewed(key)
            recipients = holders_of(CAPABILITY_FOR[kind])
            if unless is not None:
                recipients = [user for user in recipients if not unless(user)]
            return alert_staff(recipients, kind=kind, key=key, url=url, who=who, detail=detail)
    except Exception:  # noqa: BLE001 - boundary: an alert never takes down what it is about
        logger.exception("Could not alert the staff to %s", key)
        return 0


# --- What each alert is about, by key ---


def report_key(report) -> str:
    return f"report:{report.pk}"


def sign_up_key(asked) -> str:
    return f"sign_up:{asked.pk}"


def appeal_key(appeal) -> str:
    return f"appeal:{appeal.pk}"


def held_key(sender: str, note: str) -> str:
    """Name a held note by sender and address, hashed: both are peers' addresses of any length.

    A note held for three members is one note, one alert.
    """
    digest = hashlib.sha256(f"{sender}\n{note}".encode()).hexdigest()[:24]
    return f"held:{digest}"


# --- The alerts this app raises itself ---


def alert_appeal(appeal) -> int:
    """Alert whoever may answer ``appeal``: never the moderator who made the decision."""
    from .appeals import may_answer

    member = appeal.decision.member
    profile = getattr(member, "userprofile", None)
    return alert(
        Notification.ALERT_APPEAL,
        key=appeal_key(appeal),
        url=reverse("moderation_appeal", args=[appeal.pk]),
        who={
            "name": getattr(profile, "name", "") or member.get_username(),
            "handle": f"@{member.get_username()}",
            "avatar": getattr(profile, "avatar_url", "") or "",
        },
        unless=lambda user: not may_answer(user, appeal),
    )


# --- What went away with nobody dealing with it ---


def _still_waiting(kind: str, keys: list[str]) -> set[str]:
    """Return which of ``keys`` still name something waiting for the staff."""
    ids = [key.rpartition(":")[2] for key in keys]
    if kind == Notification.ALERT_REPORT:
        numbers = [int(pk) for pk in ids if pk.isdigit()]
        open_ = FediReport.objects.filter(pk__in=numbers, resolved_at__isnull=True)
        return {f"report:{pk}" for pk in open_.values_list("pk", flat=True)}
    if kind == Notification.ALERT_SIGN_UP:
        numbers = [int(pk) for pk in ids if pk.isdigit()]
        waiting = waiting_for_moderators().filter(pk__in=numbers)
        return {f"sign_up:{pk}" for pk in waiting.values_list("pk", flat=True)}
    if kind == Notification.ALERT_APPEAL:
        numbers = [int(pk) for pk in ids if pk.isdigit()]
        pending = Appeal.objects.filter(pk__in=numbers, state=AppealState.PENDING)
        return {f"appeal:{pk}" for pk in pending.values_list("pk", flat=True)}
    held = FediInboxActivity.objects.filter(status=FediInboxActivity.HELD).values_list(
        "pk", "held_sender", "held_note_id"
    )
    return {held_key(sender, note or f"#{pk}") for pk, sender, note in held}


def settle_vanished_alerts() -> int:
    """Say "resolved" on the alerts whose subject went with nobody dealing with it; return how many.

    Expired sign-ups, deleted or aged held notes, appeals gone with their account.
    """
    settled = 0
    prefix = alert_address("")
    for kind in (
        Notification.ALERT_REPORT,
        Notification.ALERT_SIGN_UP,
        Notification.ALERT_APPEAL,
        Notification.ALERT_HELD,
    ):
        keys = sorted(
            {
                address.removeprefix(prefix)
                for address in Notification.objects.filter(
                    kind=kind, handled_at__isnull=True
                ).values_list("object_id", flat=True)
            }
        )
        if not keys:
            continue
        waiting = _still_waiting(kind, keys)
        for key in keys:
            if key not in waiting:
                settled += alert_handled(key)
    return settled
