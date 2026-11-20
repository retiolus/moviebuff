"""The tabs of the administration area, grouped, each shown to whoever may open it."""

from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from .access import capabilities_of
from .models import Capability
from .selectors import waiting_for

# Each group is (key, label, icon, tabs); each tab is (key, label, url name, icon,
# the capability or capabilities that open it). The order is the reading order:
# whoever may open several pages lands on the first of them.
GROUPS = [
    (
        "queues",
        pgettext_lazy("administration", "To handle"),
        "bi-inbox",
        [
            (
                "home",
                pgettext_lazy("moderation", "Waiting"),
                "moderation_home",
                "bi-inbox",
                Capability.VIEW_DASHBOARD,
            ),
            ("reports", _("Reports"), "moderation_reports", "bi-flag", Capability.MANAGE_REPORTS),
            (
                "held",
                pgettext_lazy("moderation", "Held"),
                "moderation_held",
                "bi-shield-exclamation",
                Capability.MANAGE_REPORTS,
            ),
            (
                "appeals",
                _("Appeals"),
                "moderation_appeals",
                "bi-chat-left-text",
                Capability.MANAGE_APPEALS,
            ),
            (
                "sign_ups",
                _("Sign-ups"),
                "moderation_sign_ups",
                "bi-person-plus",
                Capability.MANAGE_SIGN_UPS,
            ),
        ],
    ),
    (
        "accounts",
        pgettext_lazy("administration", "Accounts"),
        "bi-people",
        [
            (
                "accounts",
                _("Accounts"),
                "moderation_accounts",
                "bi-people",
                (Capability.MANAGE_FEDERATION, Capability.MANAGE_USERS),
            ),
            (
                "servers",
                _("Servers"),
                "moderation_servers",
                "bi-hdd-network",
                Capability.MANAGE_FEDERATION,
            ),
            (
                "invites",
                _("Invitations"),
                "moderation_invites",
                "bi-envelope-paper",
                (Capability.INVITE_USERS, Capability.MANAGE_SIGN_UPS),
            ),
            (
                "hashtags",
                _("Hashtags"),
                "moderation_hashtags",
                "bi-hash",
                Capability.MANAGE_TAXONOMIES,
            ),
        ],
    ),
    (
        "server",
        pgettext_lazy("administration", "Server"),
        "bi-hdd-rack",
        [
            (
                "about",
                pgettext_lazy("moderation", "This server"),
                "moderation_about",
                "bi-info-circle",
                Capability.MANAGE_RULES,
            ),
            ("rules", _("Rules"), "moderation_rules", "bi-list-ol", Capability.MANAGE_RULES),
            (
                "announcements",
                _("Announcements"),
                "moderation_announcements",
                "bi-megaphone",
                Capability.MANAGE_ANNOUNCEMENTS,
            ),
            ("roles", _("Roles"), "moderation_roles", "bi-person-badge", Capability.MANAGE_ROLES),
            (
                "settings",
                pgettext_lazy("moderation", "Settings"),
                "moderation_settings",
                "bi-sliders",
                Capability.MANAGE_SETTINGS,
            ),
        ],
    ),
    (
        "monitoring",
        pgettext_lazy("administration", "Monitoring"),
        "bi-activity",
        [
            (
                "figures",
                _("Figures"),
                "moderation_figures",
                "bi-graph-up",
                Capability.VIEW_DASHBOARD,
            ),
            (
                "log",
                pgettext_lazy("moderation", "Log"),
                "moderation_log",
                "bi-journal-text",
                Capability.VIEW_AUDIT_LOG,
            ),
            ("health", _("Health"), "moderation_health", "bi-heart-pulse", Capability.VIEW_DEVOPS),
        ],
    ),
]


def _opens(held, needs) -> bool:
    """A tab naming several capabilities opens to any of them."""
    return bool(held & (set(needs) if isinstance(needs, tuple) else {needs}))


def _groups(user, current: str) -> list[dict]:
    held = capabilities_of(user)
    groups = []
    for key, label, icon, tabs in GROUPS:
        opened = [
            {
                "key": tab_key,
                "label": tab_label,
                "url": reverse(url_name),
                "icon": tab_icon,
                "current": tab_key == current,
                "waiting": 0,
            }
            for tab_key, tab_label, url_name, tab_icon, needs in tabs
            if _opens(held, needs)
        ]
        if opened:
            groups.append(
                {
                    "key": key,
                    "label": label,
                    "icon": icon,
                    "url": opened[0]["url"],
                    "tabs": opened,
                    "current": any(tab["current"] for tab in opened),
                    "waiting": 0,
                }
            )
    return groups


def sections_for(user, current: str, waiting: list[dict] | None = None) -> list[dict]:
    """The groups ``user`` may open, each with its tabs; a group with none is left out.

    The group holding ``current`` is the one whose tabs the page shows; a
    group's own link opens the first tab of it ``user`` may open. A queue's tab
    carries how many items wait in it, and its group the sum, so what waits is
    seen from any page of the area. ``waiting`` is ``waiting_for(user)`` where
    the page has already counted it.
    """
    groups = _groups(user, current)
    counted = {
        queue["key"]: queue["count"]
        for queue in (waiting_for(user) if waiting is None else waiting)
    }
    for group in groups:
        for tab in group["tabs"]:
            tab["waiting"] = counted.get(tab["key"], 0)
        group["waiting"] = sum(tab["waiting"] for tab in group["tabs"])
    return groups


def first_section_url(user) -> str:
    """Where somebody on the staff lands, which is the first tab they may open.

    Asked on every page through ``may_enter``, so nothing is counted for it.
    """
    groups = _groups(user, "")
    return groups[0]["url"] if groups else ""


def may_enter(user) -> bool:
    """Say whether the area has a page ``user`` may open, which is what earns a way in."""
    return bool(first_section_url(user))
