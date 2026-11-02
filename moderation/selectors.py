"""What the moderation pages read: what is waiting, the log, the roles and who holds them."""

from django.contrib.auth import get_user_model
from django.db.models import Count, Q

from fedi.models import FediReport
from users.models import SignUpRequest

from .access import capabilities_of
from .models import Capability, ModerationAction, Role, StaffMember


def waiting_for(user) -> list[dict]:
    """Return what is waiting on a moderator, limited to what ``user`` may handle.

    Each entry is ``{"key", "count"}``; a queue ``user`` may not handle is left
    out rather than counted, since a number they can do nothing about is noise.
    """
    held = capabilities_of(user)
    waiting = []
    if Capability.MANAGE_REPORTS in held:
        waiting.append(
            {"key": "reports", "count": FediReport.objects.filter(resolved_at__isnull=True).count()}
        )
    if Capability.MANAGE_SIGN_UPS in held:
        waiting.append({"key": "sign_ups", "count": SignUpRequest.objects.count()})
    return waiting


# The groups the log can be narrowed to, each the kinds it covers.
LOG_GROUPS = {
    "roles": [kind for kind in ModerationAction.Kind.values if kind.startswith("role.")],
    "accounts": [kind for kind in ModerationAction.Kind.values if kind.startswith("account.")],
}


def log_lines(*, group: str = "", by: str = ""):
    """Return the log, newest first, narrowed to a group of kinds and to an author."""
    lines = ModerationAction.objects.select_related("by")
    if group in LOG_GROUPS:
        lines = lines.filter(kind__in=LOG_GROUPS[group])
    if by:
        lines = lines.filter(by_label__iexact=by)
    return lines


def roles_with_holders():
    """Return every role, highest first, with how many hold it and who."""
    return Role.objects.annotate(holder_count=Count("holders")).prefetch_related("holders__user")


def superusers():
    """Return the accounts standing above every role, in the order of their names."""
    return get_user_model().objects.filter(is_superuser=True, is_active=True).order_by("username")


def holders_of(role: Role):
    return StaffMember.objects.filter(role=role).select_related("user", "granted_by")


def member_named(username: str):
    """Return the active local account called ``username``, whatever its case, or ``None``."""
    name = username.strip().lstrip("@")
    if not name:
        return None
    return get_user_model().objects.filter(Q(username__iexact=name), is_active=True).first()
