"""How this server treats sensitive titles, as the staff sets it, each change logged."""

from django.core.exceptions import PermissionDenied
from django.db import transaction

from movies.services import sensitive_titles_save

from ..access import can
from ..models import Capability, ModerationAction
from .log import record


@transaction.atomic
def sensitive_titles_change(*, by, treatments: dict[str, str]) -> dict:
    """Save how each kind of sensitive title is treated here. Returns what changed."""
    if not can(by, Capability.MANAGE_SETTINGS):
        raise PermissionDenied
    changes = sensitive_titles_save(treatments)
    if changes:
        record(
            by=by,
            kind=ModerationAction.Kind.SENSITIVE_TITLES_CHANGED,
            target_label="",
            data=changes,
        )
    return changes
