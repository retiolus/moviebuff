"""What the server itself says to a member, in words drawn at read time.

Rows of these kinds store a short code (``warn``, ``no_violation``…) and never
a sentence: the page and the push each draw it in the reader's language, which
the moderator who caused it does not share.
"""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _

from .models import Notification

DECISIONS = {
    "warn": _("The moderators warned you."),
    "limit": _("The moderators limited your account."),
    "freeze": _("The moderators froze your account."),
    "suspend": _("The moderators suspended your account."),
    "lift": _("The moderators lifted the restriction on your account."),
    "remove": _("The moderators removed one of your posts."),
    "review": _("The moderators removed one of your reviews."),
}
# A decision kind this table does not know yet still has to say something.
DECISION_OTHER = _("The moderators made a decision about your account.")

OUTCOMES = {
    "action_taken": _("A report you sent was closed: the moderators acted on it."),
    "no_violation": _(
        "A report you sent was closed: the moderators found it breaks neither the law "
        "nor this server's rules."
    ),
}
OUTCOME_OTHER = _("A report you sent was closed: the moderators dealt with it.")

APPEALS = {
    "accepted": _("Your appeal was accepted."),
    "rejected": _("Your appeal was turned down."),
}
APPEAL_OTHER = _("Your appeal was answered.")

EXPORT_READY = _("Your data export is ready to download.")

# The detail is the name of the kind of server, which no language translates.
UNPLACED_FROM = _("%(server)s sent titles nothing here could place. Say what they are.")
UNPLACED = _("Your media server sent titles nothing here could place. Say what they are.")

# Kinds no other account is behind: the server tells the member itself.
TOLD_BY_THE_SERVER = (
    Notification.DECISION,
    Notification.OUTCOME,
    Notification.APPEAL,
    Notification.EXPORT,
    Notification.UNPLACED,
)


def said_by_the_server(kind: str, detail: str) -> str:
    """Return the sentence for a row no account is behind, or ``""`` for any other kind."""
    if kind == Notification.DECISION:
        return str(DECISIONS.get(detail, DECISION_OTHER))
    if kind == Notification.OUTCOME:
        return str(OUTCOMES.get(detail, OUTCOME_OTHER))
    if kind == Notification.APPEAL:
        return str(APPEALS.get(detail, APPEAL_OTHER))
    if kind == Notification.EXPORT:
        return str(EXPORT_READY)
    if kind == Notification.UNPLACED:
        return str(UNPLACED_FROM % {"server": detail}) if detail else str(UNPLACED)
    return ""


def link_label(kind: str) -> str:
    """Return what the line's link is called; an outcome leads nowhere beyond the page itself."""
    if kind == Notification.DECISION:
        return str(_("Read why"))
    if kind == Notification.APPEAL:
        return str(_("See your account"))
    if kind == Notification.EXPORT:
        return str(_("Download"))
    if kind == Notification.UNPLACED:
        return str(_("Sort them"))
    return ""
