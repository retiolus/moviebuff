"""What the staff does to a member's account, each change logged with it."""

from django.db import transaction

from users.two_factor import turn_off

from ..models import ModerationAction
from .log import record


@transaction.atomic
def two_factor_off(*, by, user, via: str = "") -> bool:
    """Turn off ``user``'s two-step sign-in; return whether it was on.

    Their sign-up address was never verified: be sure who is asking before doing it.
    """
    was_on = turn_off(user)
    if was_on:
        record(
            by=by,
            kind=ModerationAction.Kind.TWO_FACTOR_OFF,
            target_label=user.get_username(),
            target_ref=f"user:{user.pk}",
            data={"via": via} if via else {},
        )
    return was_on
