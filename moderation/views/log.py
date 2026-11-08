"""The moderation log: who did what, newest first."""

from django.utils.translation import gettext as _

from fedi.models import FediDomainBlock, ReportCategory, ReportOutcome
from moviebuff.pagination import page_of, paged_render

from ..access import can, staff_required
from ..forms import InstanceForm
from ..models import Capability, ModerationAction
from ..sections import sections_for
from ..selectors import LOG_GROUPS, log_lines

LINES_PER_PAGE = 50

# Kinds whose target is a member, written as a handle.
ABOUT_A_MEMBER = {
    ModerationAction.Kind.ROLE_GRANTED,
    ModerationAction.Kind.ROLE_REVOKED,
    ModerationAction.Kind.TWO_FACTOR_OFF,
}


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
    elif line.kind in ABOUT_A_MEMBER:
        line.target_shown = f"@{line.target_label}"
    else:
        line.target_shown = line.target_label
    line.changes = _changes(line)
    kind, _sep, pk = line.target_ref.partition(":")
    line.report_id = int(pk) if kind == "report" and pk.isdigit() else None
    line.server_host = pk if kind in ("domain", "server") else ""
    outcome = (line.data or {}).get("outcome", "")
    line.outcome_shown = dict(ReportOutcome.choices).get(outcome, "")
    return line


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
            "lines": [shown(line) for line in page.object_list],
            "next_page_url": next_page_url,
            "group": group,
            "by": by,
            "may_open_reports": can(request.user, Capability.MANAGE_REPORTS),
            "may_open_servers": can(request.user, Capability.MANAGE_FEDERATION),
        },
    )
