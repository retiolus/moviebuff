"""What ends on its own for a member: a limit or freeze running out, a suspension erasing.

Each account is handled under its profile lock, re-reading what a moderator may have changed.
"""

import logging
from datetime import datetime

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from moviebuff.logs import log_evt
from users.models import HIDDEN_RESTRICTIONS, Restriction, UserProfile
from users.selectors_sign_ups import guest_waits, live_sign_ups
from users.services_restrictions import lift

from ..models import DecisionKind, ModerationAction
from .local_accounts import decide, erase, member_ref, still_hidden
from .log import record

logger = logging.getLogger(__name__)

TIMED = (Restriction.LIMITED, Restriction.FROZEN)


def due_lifts(now: datetime) -> list[tuple[int, str]]:
    """The members whose limit or freeze has run out, with which: drawn once, re-read one by one."""
    return list(
        UserProfile.objects.filter(restriction__in=TIMED, restriction_ends_at__lte=now).values_list(
            "user_id", "restriction"
        )
    )


def due_erasures(now: datetime) -> list[int]:
    """The members whose suspension or leaving has run out, drawn once and re-read one by one.

    A guest's account waits for a sign-up that takes it over.
    """
    return list(
        UserProfile.objects.filter(
            restriction__in=HIDDEN_RESTRICTIONS, restriction_ends_at__lte=now
        )
        .exclude(
            Exists(
                live_sign_ups(now).filter(guest_id=OuterRef("user_id"), refused_at__isnull=True)
            ),
            restriction=Restriction.GUEST,
        )
        .values_list("user_id", flat=True)
    )


def lift_due_restrictions(*, now: datetime | None = None) -> int:
    """Lift the limits and freezes whose time has passed, telling each member. Returns how many."""
    now = now or timezone.now()
    lifted = 0
    for user_id, restriction in due_lifts(now):
        with transaction.atomic():
            profile = (
                UserProfile.objects.select_for_update(of=("self",))
                .select_related("user")
                .filter(user_id=user_id, restriction=restriction, restriction_ends_at__lte=now)
                .first()
            )
            if profile is None or not lift(profile.user):
                continue
            with translation.override(profile.language or settings.LANGUAGE_CODE):
                reason = _("The end date set by the moderators came.")
            decide(
                by=None,
                user=profile.user,
                kind=DecisionKind.LIFT,
                reason=reason,
                rules=(),
            )
        lifted += 1
        log_evt("member.restriction_ended", user=user_id)
    return lifted


def erase_due_suspensions(*, now: datetime | None = None) -> int:
    """Erase the accounts whose suspension or leaving has run its course. Returns how many."""
    now = now or timezone.now()
    erased = 0
    for user_id in due_erasures(now):
        try:
            with transaction.atomic():
                user = get_user_model().objects.filter(pk=user_id).first()
                held = still_hidden(user, ended_by=now) if user is not None else ""
                if not held:
                    continue
                if held == Restriction.GUEST:
                    if guest_waits(user):
                        continue
                    # A visitor's import, never a member: nothing for the moderators' log.
                    erase(user)
                    log_evt("guest.expired", user=user_id)
                    continue
                data = {"automatic": True}
                if held == Restriction.LEAVING:
                    data["leaving"] = True
                record(
                    by=None,
                    kind=ModerationAction.Kind.ACCOUNT_ERASED,
                    target_label=user.get_username(),
                    target_ref=member_ref(user),
                    data=data,
                )
                erase(user)
        except Exception:  # noqa: BLE001 - one account that will not go must not keep the others
            logger.exception("Account %s could not be erased", user_id)
            continue
        erased += 1
        log_evt("member.suspension_ended", user=user_id)
    return erased
