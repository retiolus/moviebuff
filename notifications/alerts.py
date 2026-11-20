"""What the staff is alerted to, how each alert reads, and the switch that silences it.

Who receives one is not decided here: that is a question about roles, and the
moderation app, which owns them, hands over the list (see
``moderation.services.alerts``). What is decided here is everything a member's
notifications are made of — the switch on their profile, the sentence in their
language, the queue a pile of them leads to.
"""

from __future__ import annotations

from django.urls import reverse
from django.utils.safestring import SafeData, mark_safe
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext, pgettext_lazy

from users.models import ReleaseAlerts

from .models import Notification

# Which profile switch decides whether an alert of each kind is written at all,
# and what it is called in Settings, in the order a moderator reads them: the
# three that wait on somebody, then the two that inform, then the machinery.
# One is not a switch but a choice among ``choices``, stored as its value.
SWITCHES = (
    {
        "kind": Notification.ALERT_REPORT,
        "field": "alert_on_report",
        "label": gettext_lazy("A report comes in"),
    },
    {
        "kind": Notification.ALERT_SIGN_UP,
        "field": "alert_on_sign_up",
        "label": gettext_lazy("A sign-up waits for approval"),
    },
    {
        "kind": Notification.ALERT_APPEAL,
        "field": "alert_on_appeal",
        "label": gettext_lazy("A member appeals a decision"),
    },
    {
        "kind": Notification.ALERT_HELD,
        "field": "alert_on_held",
        "label": gettext_lazy("A mention is held as possible spam"),
    },
    {
        "kind": Notification.ALERT_JOINED,
        "field": "alert_on_joined",
        "label": gettext_lazy("Someone joins without approval"),
    },
    {
        "kind": Notification.ALERT_HEALTH,
        "field": "alert_on_health",
        "label": gettext_lazy("The health page finds a problem"),
    },
    {
        "kind": Notification.ALERT_RELEASE,
        "field": "alert_on_release",
        "label": gettext_lazy("A new version of MovieBuff is out"),
        "choices": ReleaseAlerts.choices,
    },
)

SWITCH_FOR = {entry["kind"]: entry["field"] for entry in SWITCHES}
ALERT_KINDS = tuple(SWITCH_FOR)
SWITCH_FIELDS = tuple(SWITCH_FOR.values())
CHOICE_FIELDS = tuple(entry["field"] for entry in SWITCHES if "choices" in entry)

# How a release's alert records that it carries a security fix, after its number.
SECURITY_MARK = "+security"


def release_detail(version: str, *, security: bool) -> str:
    """Return what a release's alert keeps of it: its number, and whether it fixes a hole."""
    return version + (SECURITY_MARK if security else "")


def release_of(detail: str) -> tuple[str, bool]:
    """Read back :func:`release_detail`: the version, and whether it is a security fix."""
    if detail.endswith(SECURITY_MARK):
        return detail.removesuffix(SECURITY_MARK), True
    return detail, False


def switched_on(profile, kind: str) -> bool:
    """Say whether ``profile`` hears of ``kind`` at all, whatever a given alert of it says."""
    value = getattr(profile, SWITCH_FOR[kind], False)
    if kind == Notification.ALERT_RELEASE:
        return value in (ReleaseAlerts.ALL, ReleaseAlerts.SECURITY)
    return bool(value)


def wants(profile, kind: str, detail: str = "") -> bool:
    """Say whether ``profile`` hears of this alert: its switch, or for a release its choice."""
    if kind == Notification.ALERT_RELEASE:
        value = getattr(profile, SWITCH_FOR[kind], ReleaseAlerts.ALL)
        return value == ReleaseAlerts.ALL or (
            value == ReleaseAlerts.SECURITY and release_of(detail)[1]
        )
    return switched_on(profile, kind)


# Where a pile of them is dealt with, by URL name. A single alert leads to what
# it is about; several lead to the list they are all in.
QUEUE_FOR = {
    Notification.ALERT_REPORT: ("moderation_reports", ""),
    Notification.ALERT_SIGN_UP: ("moderation_sign_ups", ""),
    Notification.ALERT_APPEAL: ("moderation_appeals", ""),
    Notification.ALERT_HELD: ("moderation_held", ""),
    # Named, since the accounts' list opens on other servers' for whoever moderates both.
    Notification.ALERT_JOINED: ("moderation_accounts", "?scope=local"),
    Notification.ALERT_HEALTH: ("moderation_health", ""),
    # A pile of them leads where its newest does (see where_it_leads); this is
    # where one with no address goes, a page every manager of the server may open.
    Notification.ALERT_RELEASE: ("moderation_settings", ""),
}

# What each problem the health watch can find is called. The key stored on the
# row is the problem's own name, read here in the reader's language; one whose
# name carries a detail (a task, a check) puts it after a colon.
PROBLEMS = {
    "queues:unreachable": gettext_lazy("the task queue does not answer"),
    "beat:failed": gettext_lazy("a task on a clock failed: %(detail)s"),
    "beat:overdue": gettext_lazy("a task on a clock is overdue: %(detail)s"),
    "deliveries:failing": gettext_lazy("most deliveries to other servers are failing"),
    "deliveries:stalled": gettext_lazy("deliveries have been queued for over two hours"),
    "inbox:backlog": gettext_lazy("the inbox is falling behind"),
    "farewells:stranded": gettext_lazy("farewells are left with nobody to carry them"),
    "migrations:pending": gettext_lazy("migrations are waiting to be applied"),
    "configuration:email": gettext_lazy("the server sends no e-mail"),
    "configuration:web_push": gettext_lazy("Web Push is off"),
    "configuration:trusted_proxies": gettext_lazy("TRUSTED_PROXIES is empty"),
    "configuration:signed_fetch": gettext_lazy("reads from other servers are not signed"),
    "configuration:activitypub": gettext_lazy("federation is off"),
    "configuration:export_dir": gettext_lazy("the exports directory cannot be written to"),
    "configuration:cache_dir": gettext_lazy("the cache directory cannot be written to"),
    "check:notifications.W001": gettext_lazy("push services refuse the contact address"),
    "check:notifications.W002": gettext_lazy("push services refuse the contact address"),
    "check": gettext_lazy("a deployment check warns: %(detail)s"),
    "disk": gettext_lazy("disk space is low"),
    "unreadable": gettext_lazy("a reading could not be taken: %(detail)s"),
}
PROBLEM_OTHER = gettext_lazy("something needs looking at")


def problem_named(key: str) -> str:
    """Return what a problem the health watch found is called, by its stored key."""
    if key in PROBLEMS:
        return str(PROBLEMS[key])
    head, _sep, detail = key.rpartition(":")
    for name in (head, head.split(":", 1)[0]):
        if name in PROBLEMS:
            said = str(PROBLEMS[name])
            return said % {"detail": detail} if "%(detail)s" in said else said
    return str(PROBLEM_OTHER)


def _said_of(kind: str, total: int) -> str:
    """Return an alert's sentence for ``total`` of them, with ``%(who)s`` to fill in.

    Spelled out kind by kind so that each pair reaches the catalogue.
    """
    if kind == Notification.ALERT_REPORT:
        return ngettext("New report: %(who)s.", "New reports: %(who)s.", total)
    if kind == Notification.ALERT_SIGN_UP:
        return ngettext("%(who)s asks to join.", "%(who)s ask to join.", total)
    if kind == Notification.ALERT_APPEAL:
        return ngettext("%(who)s appealed a decision.", "%(who)s appealed decisions.", total)
    if kind == Notification.ALERT_HELD:
        return ngettext(
            "A mention from %(who)s was held.", "Mentions from %(who)s were held.", total
        )
    return ngettext("New member: %(who)s.", "New members: %(who)s.", total)


def sentence(kind: str, who: str, total: int, detail: str = "") -> str:
    """Return what an alert says, ``who`` already safe markup for the people it names.

    A health alert names a problem instead, and counts them when there are several.
    """
    if kind == Notification.ALERT_RELEASE:
        # A pile names its newest: the one version worth upgrading to.
        return _("New version: MovieBuff %(version)s") % {"version": release_of(detail)[0]}
    if kind == Notification.ALERT_HEALTH:
        if total > 1:
            return ngettext(
                "Health: %(count)s problem found.", "Health: %(count)s problems found.", total
            ) % {"count": total}
        return _("Health: %(problem)s.") % {"problem": problem_named(detail)}
    said = _said_of(kind, total) % {"who": who}
    # Safe only when the names were: a push is handed them as plain text.
    return mark_safe(said) if isinstance(who, SafeData) else said


def where_it_leads(kind: str, url: str, total: int) -> str:
    """Return where following an alert's line goes: what it is about, or its queue."""
    # Releases pile as one news, the newest; its address was chosen for its reader,
    # who may not be let into the health page the others lead to.
    if kind == Notification.ALERT_RELEASE and url:
        return url
    if total > 1 or not url:
        name, query = QUEUE_FOR[kind]
        return reverse(name) + query
    return url


def badge(kind: str, detail: str) -> str:
    """Return the word an alert is marked with beside its sentence, or ``""``.

    A release that fixes a security hole is the one not to leave for later.
    """
    if kind == Notification.ALERT_RELEASE and release_of(detail)[1]:
        return str(_("Security"))
    return ""


LINK_LABEL = pgettext_lazy("an alert's link", "Open in Administration")


def handled_note(*, by_id, by_label: str, handled: int, total: int, reader_id) -> str:
    """Return what a line says of what the staff already did about it, or ``""``.

    One alert says who handled it, and a problem gone of itself that it went; a
    pile counts how many of its alerts are done.
    """
    if not handled:
        return ""
    if total > 1:
        if handled >= total:
            return str(_("All already handled."))
        return _("Already handled: %(handled)s of %(total)s.") % {
            "handled": handled,
            "total": total,
        }
    if by_id is not None and by_id == reader_id:
        return str(_("Handled by you."))
    if by_label:
        return _("Already handled by %(name)s.") % {"name": by_label}
    return str(_("Resolved."))
