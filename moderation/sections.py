"""The tabs across the top of the moderation area, each shown to whoever may open it."""

from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from .access import capabilities_of
from .models import Capability

SECTIONS = [
    ("home", _("Waiting"), "moderation_home", "bi-inbox", Capability.VIEW_DASHBOARD),
    ("reports", _("Reports"), "moderation_reports", "bi-flag", Capability.MANAGE_REPORTS),
    ("servers", _("Servers"), "moderation_servers", "bi-hdd-network", Capability.MANAGE_FEDERATION),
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
]


def sections_for(user, current: str) -> list[dict]:
    held = capabilities_of(user)
    return [
        {
            "key": key,
            "label": label,
            "url": reverse(url_name),
            "icon": icon,
            "current": key == current,
        }
        for key, label, url_name, icon, capability in SECTIONS
        if capability in held
    ]


def first_section_url(user) -> str:
    """Where somebody on the staff lands, which is the first tab they may open."""
    sections = sections_for(user, "")
    return sections[0]["url"] if sections else ""


def may_enter(user) -> bool:
    """Say whether the area has a page ``user`` may open, which is what earns a way in."""
    return bool(first_section_url(user))
