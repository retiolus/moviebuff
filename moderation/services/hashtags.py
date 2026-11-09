"""What the staff does about hashtags: hiding one's page here, and showing it again."""

from django.core.exceptions import PermissionDenied
from django.db import transaction

from fedi.services.hashtags import hide_hashtag, show_hashtag

from ..access import can
from ..models import Capability, ModerationAction
from .log import record


def _may_handle(by) -> None:
    if not can(by, Capability.MANAGE_TAXONOMIES):
        raise PermissionDenied


def _logged(*, by, kind: str, key: str) -> None:
    record(by=by, kind=kind, target_label=f"#{key}", target_ref=f"hashtag:{key}")


@transaction.atomic
def hashtag_hide(*, by, key: str) -> bool:
    """Make the hashtag's page show nothing here. Returns whether it was shown until now."""
    _may_handle(by)
    hidden = hide_hashtag(key)
    if hidden:
        _logged(by=by, kind=ModerationAction.Kind.HASHTAG_HIDDEN, key=key)
    return hidden


@transaction.atomic
def hashtag_show(*, by, key: str) -> bool:
    """Let the hashtag's page show its posts again. Returns whether it was hidden."""
    _may_handle(by)
    shown = show_hashtag(key)
    if shown:
        _logged(by=by, kind=ModerationAction.Kind.HASHTAG_SHOWN, key=key)
    return shown
