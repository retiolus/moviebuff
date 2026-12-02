"""The moderation log: who did what, newest first."""

from urllib.parse import urlencode

from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from fedi.models import FediAccountBlock, FediDomainBlock, ReportCategory, ReportOutcome
from moviebuff.pagination import page_of, paged_render
from moviebuff.sensitive import Category, Treatment
from users.models import RegistrationMode

from ..access import can, staff_required
from ..forms import InstanceForm
from ..forms_spam import SpamSettingsForm
from ..models import Capability, DecisionKind, ModerationAction
from ..sections import sections_for
from ..selectors import LOG_GROUPS, log_lines
from ..selectors_accounts import posts_named
from ..selectors_spam import REASON_WORDS

LINES_PER_PAGE = 50
TARGET_REF_MAX = ModerationAction._meta.get_field("target_ref").max_length

# Kinds whose target is a member, written as a handle.
ABOUT_A_MEMBER = {
    ModerationAction.Kind.ROLE_GRANTED,
    ModerationAction.Kind.ROLE_REVOKED,
    ModerationAction.Kind.TWO_FACTOR_OFF,
    ModerationAction.Kind.SIGN_UP_ACCEPTED,
    ModerationAction.Kind.INVITE_REVOKED,
}

REMOVALS = (ModerationAction.Kind.ENTRY_REMOVED, ModerationAction.Kind.REVIEW_REMOVED)


def _permission_labels(values) -> str:
    labels = dict(Capability.choices)
    return ", ".join(str(labels.get(value, value)) for value in values)


def _changes(line: ModerationAction) -> list[str]:
    """Say in words what a line's data holds, the way somebody reading the log wants it."""
    data = line.data or {}
    said = []
    if line.kind == ModerationAction.Kind.ROLE_CHANGED:
        if "name" in data:
            said.append(
                _("Name: %(old)s → %(new)s") % {"old": data["name"][0], "new": data["name"][1]}
            )
        if "position" in data:
            said.append(
                _("Rank: %(old)s → %(new)s")
                % {"old": data["position"][0], "new": data["position"][1]}
            )
        if "permissions" in data:
            old, new = (set(side) for side in data["permissions"])
            if new - old:
                said.append(
                    _("Permissions given: %(list)s")
                    % {"list": _permission_labels(sorted(new - old))}
                )
            if old - new:
                said.append(
                    _("Permissions taken away: %(list)s")
                    % {"list": _permission_labels(sorted(old - new))}
                )
    elif line.kind == ModerationAction.Kind.ROLE_CREATED and "position" in data:
        said.append(_("Rank: %(rank)s") % {"rank": data["position"]})
        if data.get("permissions"):
            said.append(
                _("Permissions: %(list)s") % {"list": _permission_labels(data["permissions"])}
            )
    elif line.kind == ModerationAction.Kind.ROLE_DELETED and data.get("holders"):
        said.append(
            _("Held by: %(list)s") % {"list": ", ".join(f"@{name}" for name in data["holders"])}
        )
    elif line.kind == ModerationAction.Kind.RULE_CHANGED and data.get("before"):
        said.append(_("Before: %(text)s") % {"text": data["before"]})
    elif line.kind == ModerationAction.Kind.RULE_MOVED and "to" in data:
        said.append(_("Now number %(position)s") % {"position": data["to"]})
    elif line.kind == ModerationAction.Kind.REPORT_CHANGED:
        categories = dict(ReportCategory.choices)
        if "category" in data:
            old, new = data["category"]
            said.append(
                _("Category: %(old)s → %(new)s")
                % {"old": categories.get(old, old), "new": categories.get(new, new)}
            )
        if "rules" in data:
            said.append(_("Rules cited changed"))
    elif line.kind in (ModerationAction.Kind.DOMAIN_BLOCKED, ModerationAction.Kind.DOMAIN_CHANGED):
        said.extend(_block_changes(data))
    elif line.kind in (
        ModerationAction.Kind.ACCOUNT_LIMITED,
        ModerationAction.Kind.ACCOUNT_SUSPENDED,
    ):
        said.extend(_account_block_changes(data))
    elif line.kind in (
        ModerationAction.Kind.APPEAL_ACCEPTED,
        ModerationAction.Kind.APPEAL_REJECTED,
    ):
        kinds = dict(DecisionKind.choices)
        if data.get("kind") in kinds:
            said.append(_("Against: %(kind)s") % {"kind": kinds[data["kind"]]})
    elif line.kind == ModerationAction.Kind.POST_REMOVED and data.get("note"):
        said.append(_("Note: %(text)s") % {"text": data["note"]})
    elif line.kind in REMOVALS and data.get("entry"):
        said.append(_("Removed: %(what)s") % {"what": data["entry"].get("title", "")})
    elif line.kind == ModerationAction.Kind.INVITE_REVOKED and data.get("why") == "role":
        said.append(_("Its maker may no longer invite"))
    elif line.kind == ModerationAction.Kind.SIGN_UP_SETTINGS_CHANGED:
        said.extend(_sign_up_changes(data))
    elif line.kind == ModerationAction.Kind.INVITE_CREATED:
        said.extend(_invite_terms(data))
    elif line.kind in (
        ModerationAction.Kind.MENTION_RELEASED,
        ModerationAction.Kind.MENTION_REJECTED,
    ):
        said.extend(_held_changes(data))
    elif line.kind == ModerationAction.Kind.SPAM_SETTINGS_CHANGED:
        said.extend(_spam_settings_changes(data))
    elif line.kind == ModerationAction.Kind.SENSITIVE_TITLES_CHANGED:
        treatments = dict(Treatment.choices)
        said.extend(
            f"{Category(kind).label}: {treatments.get(was, was)} → {treatments.get(now, now)}"
            for kind, (was, now) in data.items()
            if kind in Category.values
        )
    elif line.kind == ModerationAction.Kind.INSTANCE_CHANGED and data.get("fields"):
        labels = InstanceForm.base_fields
        said.append(
            _("Changed: %(list)s")
            % {
                "list": ", ".join(
                    str(labels[name].label) if name in labels else name for name in data["fields"]
                )
            }
        )
    return said


def _held_changes(data: dict) -> list[str]:
    said = []
    reasons = [REASON_WORDS.get(code, code) for code in data.get("reasons") or []]
    if reasons:
        said.append(_("Held because: %(list)s") % {"list": ", ".join(str(r) for r in reasons)})
    rows = data.get("rows")
    if isinstance(rows, int) and rows > 1:
        said.append(ngettext("%(count)d delivery", "%(count)d deliveries", rows) % {"count": rows})
    return said


def _spam_settings_changes(data: dict) -> list[str]:
    labels = SpamSettingsForm.base_fields
    said = []
    if data.get("fields"):
        said.append(
            _("Changed: %(list)s")
            % {
                "list": ", ".join(
                    str(labels[name].label) if name in labels else name for name in data["fields"]
                )
            }
        )
    if isinstance(data.get("keyword_lines"), int):
        count = data["keyword_lines"]
        said.append(
            ngettext("%(count)d listed word or phrase", "%(count)d listed words or phrases", count)
            % {"count": count}
        )
    return said


def _account_block_changes(data: dict) -> list[str]:
    severities = dict(FediAccountBlock.Severity.choices)
    said = []
    severity = data.get("severity")
    if isinstance(severity, list):
        old, new = severity
        if old != new:
            said.append(
                _("What it does: %(old)s → %(new)s")
                % {"old": severities.get(old, old), "new": severities.get(new, new)}
            )
    elif severity:
        said.append(_("What it does: %(new)s") % {"new": severities.get(severity, severity)})
    if data.get("reason_changed"):
        said.append(_("Note for the moderators changed"))
    return said


def _sign_up_changes(data: dict) -> list[str]:
    modes = dict(RegistrationMode.choices)
    default = _("as the server's configuration says")
    said = []
    if isinstance(data.get("mode"), list):
        old, new = (modes.get(side, default) if side else default for side in data["mode"])
        said.append(_("Who can sign up: %(old)s → %(new)s") % {"old": old, "new": new})
    required = data.get("reason_required")
    if isinstance(required, list):
        said.append(
            _("Applicants are asked why they want to join")
            if required[1]
            else _("Applicants are not asked why they want to join")
        )
    if "closed_message" in data:
        said.append(_("Message while sign-ups are closed changed"))
    return said


def _invite_terms(data: dict) -> list[str]:
    said = []
    if data.get("expires_at"):
        when = parse_datetime(data["expires_at"])
        if when is not None:
            said.append(
                _("Until %(when)s")
                % {"when": date_format(timezone.localtime(when), "DATETIME_FORMAT")}
            )
    if data.get("max_uses"):
        count = data["max_uses"]
        said.append(
            ngettext("At most %(count)d account", "At most %(count)d accounts", count)
            % {"count": count}
        )
    return said


def _block_changes(data: dict) -> list[str]:
    severities = dict(FediDomainBlock.Severity.choices)
    said = []
    severity = data.get("severity")
    if isinstance(severity, list):
        old, new = severity
        said.append(
            _("What it does: %(old)s → %(new)s")
            % {"old": severities.get(old, old), "new": severities.get(new, new)}
        )
    elif severity:
        said.append(_("What it does: %(new)s") % {"new": severities.get(severity, severity)})
    reports = data.get("reject_reports")
    if reports is True or (isinstance(reports, list) and reports[1]):
        said.append(_("Its reports are refused"))
    elif isinstance(reports, list):
        said.append(_("Its reports are taken again"))
    if "public_comment" in data:
        said.append(_("Public comment changed"))
    hidden = data.get("obfuscate")
    if isinstance(hidden, list):
        said.append(
            _("Name hidden on the About page")
            if hidden[1]
            else _("Name shown in full on the About page")
        )
    if "reason" in data:
        said.append(_("Note for the moderators changed"))
    return said


def shown(line: ModerationAction) -> ModerationAction:
    """Ready ``line`` to be drawn: who did it, to whom, and what its data says."""
    nobody = _("somebody")
    line.by_shown = f"@{line.by_label}" if line.by_label else nobody
    if not line.target_label:
        line.target_shown = nobody
    elif line.kind in ABOUT_A_MEMBER or line.target_ref.startswith("user:"):
        line.target_shown = f"@{line.target_label}"
    else:
        line.target_shown = line.target_label
    line.changes = _changes(line)
    kind, _sep, pk = line.target_ref.partition(":")
    # An action taken from a report names it in its data.
    asked = pk if kind == "report" else (line.data or {}).get("report")
    line.report_id = int(asked) if str(asked).isdigit() else None
    line.server_host = pk if kind in ("domain", "server") else ""
    # A post's line names its account in its data: its own ref is the post.
    line.account_id = {"account": pk, "post": (line.data or {}).get("account", "")}.get(kind, "")
    # A ref cut to fit its column names some other post, or none.
    whole = len(line.target_ref) < TARGET_REF_MAX
    line.post_id = pk if kind == "post" and whole else ""
    outcome = (line.data or {}).get("outcome", "")
    line.outcome_shown = dict(ReportOutcome.choices).get(outcome, "")
    return line


def lines_shown(lines) -> list[ModerationAction]:
    """:func:`shown` for each line, a post's line also saying where the post is.

    And the line of the removal still in force, so that it alone offers the post back.
    """
    lines = [shown(line) for line in lines]
    posts = posts_named({line.post_id for line in lines if line.post_id})
    for line in lines:
        post = posts.get(line.post_id, {})
        line.post_url = post.get("url", "")
        line.post_removed = post.get("removal") is not None
        line.post_restorable = post.get("removal") == line.pk
    return lines


@staff_required(Capability.VIEW_AUDIT_LOG)
def moderation_log(request):
    group = request.GET.get("group", "")
    if group not in LOG_GROUPS:
        group = ""
    # A NUL is no name anybody has, and PostgreSQL refuses it in a query.
    by = request.GET.get("by", "").replace("\x00", "").strip().lstrip("@")[:150]
    page, next_page_url = page_of(request, log_lines(group=group, by=by), LINES_PER_PAGE)
    return paged_render(
        request,
        "moderation/log.html",
        "moderation/partials/log_lines.html",
        {
            "sections": sections_for(request.user, "log"),
            "lines": lines_shown(page.object_list),
            "next_page_url": next_page_url,
            "group": group,
            "by": by,
            "may_open_reports": can(request.user, Capability.MANAGE_REPORTS),
            "may_open_servers": can(request.user, Capability.MANAGE_FEDERATION),
            "log_back": _log_url(group, by),
        },
    )


def _log_url(group: str, by: str) -> str:
    asked = urlencode({key: value for key, value in (("group", group), ("by", by)) if value})
    return reverse("moderation_log") + (f"?{asked}" if asked else "")
