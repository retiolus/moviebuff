"""Who on the staff is alerted to what: whoever holds the capability to deal with it.

The notifications app writes the lines and owns the switches; which members
receive one is a question about roles, settled here, where roles are. What
happens elsewhere — a ``Flag`` at the inbox, a mention held, a sign-up waiting
— reaches this module through a signal its own app sends, since none of those
apps may know this one exists (see :mod:`moderation.receivers`).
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
    """Return the active members holding ``capability``: superusers, and every role carrying it.

    The same reading :func:`moderation.access.can` makes of one member, made of
    everybody at once. Roles are few, so whether one carries the capability is
    read off each in Python, where ``ADMINISTRATOR`` standing for all of them is
    already worked out.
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
    """Alert whoever on the staff may deal with ``kind``. Returns how many were told.

    ``unless`` leaves out whoever it is true of: the member who caused it, or
    one who may not deal with this one in particular. ``renew`` alerts afresh
    about something already dealt with that came back.
    """
    try:
        # In a savepoint of its own: whatever raised it is a report, a sign-up
        # or a delivery that must go through whether or not the staff hears.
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


# --- What each alert is about, by key ------------------------------------------


def report_key(report) -> str:
    return f"report:{report.pk}"


def sign_up_key(asked) -> str:
    return f"sign_up:{asked.pk}"


def appeal_key(appeal) -> str:
    return f"appeal:{appeal.pk}"


def held_key(sender: str, note: str) -> str:
    """Name a held note by who sent it and its address, short enough for a key.

    Hashed because both are a peer's addresses, of any length; a note held for
    three members here is one note, and one alert.
    """
    digest = hashlib.sha256(f"{sender}\n{note}".encode()).hexdigest()[:24]
    return f"held:{digest}"


# --- The alerts this app raises itself --------------------------------------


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


# --- What went away with nobody dealing with it -------------------------------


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
    """Say "resolved" on the alerts whose subject went with nobody dealing with it.

    A sign-up left past its time, a held note its author deleted or that grew
    old, an appeal gone with its account: none of them waits any more, and an
    alert left waiting would never go. Returns how many alerts were settled.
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
