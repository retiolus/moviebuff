"""The tabs across the top of the moderation area, each shown to whoever may open it."""

from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from .access import capabilities_of
from .models import Capability

SECTIONS = [
    ("home", _("Waiting"), "moderation_home", "bi-inbox", Capability.VIEW_DASHBOARD),
    ("figures", _("Figures"), "moderation_figures", "bi-graph-up", Capability.VIEW_DASHBOARD),
    ("reports", _("Reports"), "moderation_reports", "bi-flag", Capability.MANAGE_REPORTS),
    ("held", _("Held"), "moderation_held", "bi-shield-exclamation", Capability.MANAGE_REPORTS),
    ("appeals", _("Appeals"), "moderation_appeals", "bi-chat-left-text", Capability.MANAGE_APPEALS),
    (
        "sign_ups",
        _("Sign-ups"),
        "moderation_sign_ups",
        "bi-person-plus",
        Capability.MANAGE_SIGN_UPS,
    ),
    (
        "invites",
        _("Invitations"),
        "moderation_invites",
        "bi-envelope-paper",
        (Capability.INVITE_USERS, Capability.MANAGE_SIGN_UPS),
    ),
    ("servers", _("Servers"), "moderation_servers", "bi-hdd-network", Capability.MANAGE_FEDERATION),
    (
        "accounts",
        _("Accounts"),
        "moderation_accounts",
        "bi-people",
        (Capability.MANAGE_FEDERATION, Capability.MANAGE_USERS),
    ),
    ("hashtags", _("Hashtags"), "moderation_hashtags", "bi-hash", Capability.MANAGE_TAXONOMIES),
    (
        "log",
        pgettext_lazy("moderation", "Log"),
        "moderation_log",
        "bi-journal-text",
        Capability.VIEW_AUDIT_LOG,
    ),
    ("roles", _("Roles"), "moderation_roles", "bi-person-badge", Capability.MANAGE_ROLES),
    ("rules", _("Rules"), "moderation_rules", "bi-list-ol", Capability.MANAGE_RULES),
    (
        "about",
        pgettext_lazy("moderation", "This server"),
        "moderation_about",
        "bi-info-circle",
        Capability.MANAGE_RULES,
    ),
    (
        "announcements",
        _("Announcements"),
        "moderation_announcements",
        "bi-megaphone",
        Capability.MANAGE_ANNOUNCEMENTS,
    ),
    ("settings", _("Settings"), "moderation_settings", "bi-sliders", Capability.MANAGE_SETTINGS),
    ("health", _("Health"), "moderation_health", "bi-heart-pulse", Capability.VIEW_DEVOPS),
]


def sections_for(user, current: str) -> list[dict]:
    """The tabs ``user`` may open; a tab naming several capabilities opens to any of them."""
    held = capabilities_of(user)
    return [
        {
            "key": key,
            "label": label,
            "url": reverse(url_name),
            "icon": icon,
            "current": key == current,
        }
        for key, label, url_name, icon, needs in SECTIONS
        if held & (set(needs) if isinstance(needs, tuple) else {needs})
    ]


def first_section_url(user) -> str:
    """Where somebody on the staff lands, which is the first tab they may open."""
    sections = sections_for(user, "")
    return sections[0]["url"] if sections else ""


def may_enter(user) -> bool:
    """Say whether the area has a page ``user`` may open, which is what earns a way in."""
    return bool(first_section_url(user))
