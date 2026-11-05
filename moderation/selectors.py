"""What the moderation pages read: what is waiting, the log, the roles and who holds them."""

import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import Count, Q
from django.utils import timezone

from fedi.models import FediReport
from users.models import SignUpRequest

from .access import capabilities_of
from .models import (
    Announcement,
    AnnouncementDismissal,
    Capability,
    InstanceInfo,
    ModerationAction,
    Role,
    ServerRule,
    StaffMember,
)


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
    "server": [
        kind
        for kind in ModerationAction.Kind.values
        if kind.startswith(("rule.", "instance.", "announcement."))
    ],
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


# The cache key of the announcements running or still to come, under the
# generation that every change moves on (services.instance).
LIVE_ANNOUNCEMENTS = "moderation:announcements:live:{generation}"
ANNOUNCEMENTS_GENERATION = "moderation:announcements:generation"
# The signed cookie where a reader keeps the announcements they closed: a visitor
# has no account to keep them on, and a session row per visitor would cost the
# database one row per click.
CLOSED_COOKIE = "moviebuff_closed"
CLOSED_COOKIE_SALT = "moderation.announcements.closed"
CLOSED_COOKIE_AGE = 30 * 24 * 3600
# How long the list is trusted before it is read again; every change moves past
# it at once.
LIVE_FOR = 300


def active_rules():
    return ServerRule.objects.filter(retired_at__isnull=True)


def instance_info() -> InstanceInfo:
    """Return what the server says about itself; an empty one until the staff writes it."""
    return InstanceInfo.objects.filter(pk=1).first() or InstanceInfo(pk=1)


def what_is_missing(info: InstanceInfo) -> list[str]:
    """Name what the About page and its companions still lack, for whoever can write it."""
    missing = []
    if not active_rules().exists():
        missing.append("rules")
    if not info.contact_email:
        missing.append("contact")
    if not info.host:
        missing.append("host")
    if not info.terms:
        missing.append("terms")
    if not info.privacy:
        missing.append("privacy")
    return missing


def _live_announcements() -> list[Announcement]:
    """Return the announcements running or still to come, read from the cache when it holds them."""
    # A generation lost from the cache is replaced by a new one, never by a
    # default an old list may still be filed under.
    generation = cache.get_or_set(ANNOUNCEMENTS_GENERATION, lambda: uuid.uuid4().hex, None)
    key = LIVE_ANNOUNCEMENTS.format(generation=generation)
    live = cache.get(key)
    if live is None:
        now = timezone.now()
        live = [
            a
            for a in Announcement.objects.filter(
                Q(ends_at__isnull=True) | Q(ends_at__gt=now)
            ).order_by("starts_at", "pk")
            if not a.is_over(now)
        ]
        cache.set(key, live, LIVE_FOR)
    return live


def running_announcements() -> list[Announcement]:
    now = timezone.now()
    return [a for a in _live_announcements() if a.starts_at <= now and not a.is_over(now)]


def closed_in_cookie(request) -> set[int]:
    """Return the announcements this browser was told to keep closed."""
    raw = request.get_signed_cookie(CLOSED_COOKIE, default="", salt=CLOSED_COOKIE_SALT)
    return {int(part) for part in raw.split(",") if part.isdigit()}


def announcements_for(request) -> list[Announcement]:
    """Return the running announcements this reader has not closed, here or on their account."""
    running = running_announcements()
    if not running:
        return []
    closed = closed_in_cookie(request)
    if request.user.is_authenticated:
        closed |= set(
            AnnouncementDismissal.objects.filter(
                user=request.user, announcement__in=[a.pk for a in running]
            ).values_list("announcement_id", flat=True)
        )
    return [a for a in running if a.pk not in closed]
