"""Reading how far a member is kept back, for whatever has to stand down for it."""

from __future__ import annotations

from datetime import datetime

from django.db.models import Q
from django.utils import timezone

from .models import HIDDEN_RESTRICTIONS, Restriction, UserProfile

# Short of a suspension, a limit only narrows who sees what a member posts; these
# stop the member's own doing, and whatever runs in their name.
HELD_BACK = (Restriction.FROZEN, *HIDDEN_RESTRICTIONS)


def restriction_in_force(
    restriction: str, ends_at: datetime | None, *, now: datetime | None = None
) -> str:
    """Return the restriction that holds today, ``""`` for none.

    A limit or a freeze whose time has passed no longer holds, though the hourly
    sweep has not lifted it yet. A suspension, or a member's own leaving, is never
    let go by the clock: when its time comes the account is erased.
    """
    if restriction in (Restriction.LIMITED, Restriction.FROZEN) and ends_at is not None:
        if ends_at <= (now or timezone.now()):
            return ""
    return restriction


def is_held_back(user_id: int) -> bool:
    """Say whether this member may neither act nor have things done in their name."""
    row = (
        UserProfile.objects.filter(user_id=user_id, restriction__in=HELD_BACK)
        .values_list("restriction", "restriction_ends_at")
        .first()
    )
    return row is not None and restriction_in_force(*row) in HELD_BACK


def held_back_q(prefix: str = "", *, now: datetime | None = None) -> Q:
    """Return the filter on profiles that are held back, for ``prefix`` leading to the profile.

    ``Q`` for an owner reached as ``owner__userprofile__`` is
    ``held_back_q("owner__userprofile__")``; exclude it to leave such members out.
    """
    now = now or timezone.now()
    return Q(**{f"{prefix}restriction__in": HIDDEN_RESTRICTIONS}) | (
        Q(**{f"{prefix}restriction": Restriction.FROZEN})
        & (
            Q(**{f"{prefix}restriction_ends_at__isnull": True})
            | Q(**{f"{prefix}restriction_ends_at__gt": now})
        )
    )
