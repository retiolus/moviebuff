"""Keeping a member back: limited, frozen or suspended, and let go again.

Only the moderators set these (``moderation.services``), and log them there,
except leaving, which only the member sets and calls off (``users.views_leaving``);
this writes the state every other app reads. A limit or a suspension reaches
every page through the cached blocks (:func:`fedi.models.account_blocks`), which
are forgotten once the change is committed.
"""

from __future__ import annotations

from datetime import datetime

from django.db import transaction
from django.utils import timezone

from fedi.models import forget_account_blocks
from fedi.services.profiles import announce_standing
from moviebuff.logs import log_evt

from .models import (
    HIDDEN_RESTRICTIONS,
    SUSPENSION_GRACE,
    Restriction,
    UserProfile,
    get_or_create_profile,
)
from .selectors_restrictions import restriction_in_force


class KeptBackByModerators(Exception):
    """The member is limited, frozen or suspended: leaving would lift that, so it waits."""

    def __init__(self, restriction: str):
        super().__init__(restriction)
        self.restriction = restriction


class MemberIsLeaving(Exception):
    """The member asked for their account to be erased, and only they may call it off."""


def _held(user):
    """The member's profile, locked by its key.

    A lock filtered on the restriction would skip, without waiting, a row whose
    leaving has not committed yet; locked by key, the row is read once that commits,
    and what is read is what gets replaced.
    """
    return UserProfile.objects.select_for_update().get(pk=get_or_create_profile(user).pk)


@transaction.atomic
def restrict(
    user, *, restriction: str, ends_at: datetime | None = None, as_the_member: bool = False
) -> bool:
    """Set how far ``user`` is kept back. Returns whether anything changed.

    Raises :class:`MemberIsLeaving` rather than replace a leaving, unless
    ``as_the_member``: nothing the moderators decide may undo what only the member
    may call off, nor put back in sight an account they took out of it.
    """
    if restriction not in Restriction.values:
        raise ValueError(restriction)
    profile = _held(user)
    if (profile.restriction, profile.restriction_ends_at) == (restriction, ends_at):
        return False
    if profile.restriction == Restriction.LEAVING and not as_the_member:
        raise MemberIsLeaving(user.get_username())
    was = profile.restriction
    profile.restriction = restriction
    profile.restriction_ends_at = ends_at
    profile.save(update_fields=["restriction", "restriction_ends_at"])
    transaction.on_commit(forget_account_blocks)
    if (was in HIDDEN_RESTRICTIONS) != (restriction in HIDDEN_RESTRICTIONS):
        _announce_standing(user)
    log_evt("member.restricted", restriction=restriction)
    return True


@transaction.atomic
def lift(user, *, only: str = "", as_the_member: bool = False) -> bool:
    """Let ``user`` be again. Returns whether they were kept back.

    With ``only``, nothing is lifted unless that is what holds, read under the
    lock: a member calling off their leaving must not lift a suspension a
    moderator set a moment before. A leaving is lifted only ``as_the_member``;
    otherwise :class:`MemberIsLeaving`.
    """
    profile = _held(user)
    if not profile.restriction or (only and profile.restriction != only):
        return False
    if profile.restriction == Restriction.LEAVING and not as_the_member:
        raise MemberIsLeaving(user.get_username())
    was = profile.restriction
    profile.restriction = ""
    profile.restriction_ends_at = None
    profile.save(update_fields=["restriction", "restriction_ends_at"])
    transaction.on_commit(forget_account_blocks)
    if was in HIDDEN_RESTRICTIONS:
        _announce_standing(user)
    log_evt("member.lifted")
    return True


@transaction.atomic
def leave(user) -> datetime:
    """Hide the account as a suspended one is, and have it erased after the grace. Returns when.

    Only the member may call it off (:func:`stay`): the moderators' own lifting
    does not, and the hourly sweep erases it once the day comes. Refused while
    the moderators keep the member back, since leaving would replace what they
    set with something the member can undo.
    """
    profile = _held(user)
    if profile.restriction == Restriction.LEAVING:
        return profile.restriction_ends_at
    held = restriction_in_force(profile.restriction, profile.restriction_ends_at)
    if held:
        raise KeptBackByModerators(held)
    ends_at = timezone.now() + SUSPENSION_GRACE
    restrict(user, restriction=Restriction.LEAVING, ends_at=ends_at, as_the_member=True)
    log_evt("member.leaving")
    return ends_at


def stay(user) -> bool:
    """Call off the member's leaving. Returns whether they were leaving."""
    return lift(user, only=Restriction.LEAVING, as_the_member=True)


def _announce_standing(user) -> None:
    """Tell the member's followers elsewhere, once committed and the blocks forgotten."""
    transaction.on_commit(lambda: announce_standing(user))
