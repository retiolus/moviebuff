"""Keeping a member back: limited, frozen or suspended, and let go again.

Only the moderators set these (``moderation.services``), and log them there;
this writes the state every other app reads. A limit or a suspension reaches
every page through the cached blocks (:func:`fedi.models.account_blocks`), which
are forgotten once the change is committed.
"""

from __future__ import annotations

from datetime import datetime

from django.db import transaction

from fedi.models import forget_account_blocks
from fedi.services.profiles import announce_standing
from moviebuff.logs import log_evt

from .models import Restriction, UserProfile, get_or_create_profile


@transaction.atomic
def restrict(user, *, restriction: str, ends_at: datetime | None = None) -> bool:
    """Set how far ``user`` is kept back. Returns whether anything changed."""
    if restriction not in Restriction.values:
        raise ValueError(restriction)
    profile = UserProfile.objects.select_for_update().get(pk=get_or_create_profile(user).pk)
    if (profile.restriction, profile.restriction_ends_at) == (restriction, ends_at):
        return False
    was = profile.restriction
    profile.restriction = restriction
    profile.restriction_ends_at = ends_at
    profile.save(update_fields=["restriction", "restriction_ends_at"])
    transaction.on_commit(forget_account_blocks)
    if Restriction.SUSPENDED in (was, restriction) and was != restriction:
        _announce_standing(user)
    log_evt("member.restricted", restriction=restriction)
    return True


@transaction.atomic
def lift(user) -> bool:
    """Let ``user`` be again. Returns whether they were kept back."""
    profile = UserProfile.objects.select_for_update().get(pk=get_or_create_profile(user).pk)
    if not profile.restriction:
        return False
    was = profile.restriction
    profile.restriction = ""
    profile.restriction_ends_at = None
    profile.save(update_fields=["restriction", "restriction_ends_at"])
    transaction.on_commit(forget_account_blocks)
    if was == Restriction.SUSPENDED:
        _announce_standing(user)
    log_evt("member.lifted")
    return True


def _announce_standing(user) -> None:
    """Tell the member's followers elsewhere, once committed and the blocks forgotten."""
    transaction.on_commit(lambda: announce_standing(user))
