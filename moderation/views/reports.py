"""Reports, for whoever handles them: the queue, one report, and what is done with it."""

from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST

from fedi.models import FediAccountBlock, FediReport, ReportCategory, ReportOrigin, ReportOutcome
from fedi.selectors import described_account
from fedi.utils_remote import is_local_iri
from fedi.views_blocks import page_of as account_page
from moviebuff.mail import can_send
from moviebuff.pagination import page_of, paged_render

from ..access import can, staff_required
from ..forms_accounts import AccountBlockForm
from ..forms_decisions import DecisionForm
from ..forms_reports import BulkCloseForm, CloseForm, NoteForm, RecategoriseForm
from ..models import Capability, DecisionKind
from ..sections import sections_for
from ..selectors import (
    REPORT_PLACES,
    REPORT_STATES,
    account_as_drawn,
    open_reports_on,
    report_history,
    report_queue,
    snapshots_as_drawn,
)
from ..selectors_accounts import account_of, held_notes
from ..selectors_members import entries_named, member_for_actor
from ..services.local_accounts import (
    MemberLeaving,
    may_act_on,
    member_decide,
    report_entries_remove,
)
from ..services.remote_accounts import account_block, report_posts_remove
from ..services.reports import (
    report_close,
    report_forward,
    report_note_add,
    report_recategorise,
    report_reopen,
    reports_close,
)
from .choices import NEWEST, OLDEST, newest_first, one_of
from .log import lines_shown
from .members import leaving_refusal

PER_PAGE = 30
SEARCH_MAX = 200
MEMBER_ACTIONS = (
    DecisionKind.WARN,
    DecisionKind.LIMIT,
    DecisionKind.FREEZE,
    DecisionKind.SUSPEND,
    "remove_posts",
)


def _filters(request) -> dict:
    """What the queue is narrowed to, read off the address and kept to known values."""

    def typed(name):
        # A NUL is no text anybody typed, and PostgreSQL refuses it in a query.
        return request.GET.get(name, "").replace("\x00", "").strip()[:SEARCH_MAX]

    state = one_of(request, "state", REPORT_STATES, "open")
    return {
        "state": state,
        "newest_first": newest_first(request, OLDEST if state == "open" else NEWEST)[1],
        "origin": one_of(request, "origin", ReportOrigin.values),
        "category": one_of(request, "category", ReportCategory.values),
        "place": one_of(request, "place", REPORT_PLACES),
        "server": typed("server").lower().removeprefix("https://").strip("/"),
        "account": typed("account"),
        "words": typed("q"),
        "sender": typed("from").lower().removeprefix("https://").strip("/"),
    }


@staff_required(Capability.MANAGE_REPORTS)
def moderation_reports(request):
    filters = _filters(request)
    page, next_page_url = page_of(request, report_queue(**filters), PER_PAGE)
    return paged_render(
        request,
        "moderation/reports.html",
        "moderation/partials/report_rows.html",
        {
            "sections": sections_for(request.user, "reports"),
            "reports": page.object_list,
            "next_page_url": next_page_url,
            "filters": filters,
            "default_newest": filters["state"] != "open",
            "origins": ReportOrigin.choices,
            "categories": ReportCategory.choices,
            "outcomes": ReportOutcome.choices,
        },
    )


@staff_required(Capability.MANAGE_REPORTS)
@require_POST
def moderation_reports_close(request):
    form = BulkCloseForm(request.POST)
    asked = request.POST.get("back", "")
    queue = reverse("moderation_reports")
    # Back to the queue as it was narrowed, and nowhere else.
    back = asked if asked.startswith(f"{queue}?") or asked == queue else queue
    if not form.is_valid():
        messages.error(request, _("Tick the reports to close, and say how they ended."))
        return redirect(back)
    reports = FediReport.objects.filter(pk__in=form.cleaned_data["reports"])
    closed = reports_close(by=request.user, reports=reports, outcome=form.cleaned_data["outcome"])
    messages.success(
        request,
        ngettext("%(count)d report closed.", "%(count)d reports closed.", closed)
        % {"count": closed},
    )
    return redirect(back)


def _category_form(report, data=None):
    form = RecategoriseForm(
        data,
        initial={"category": report.category, "rules": [rule.get("id") for rule in report.rules]},
        keep_violation=report.category == ReportCategory.VIOLATION,
    )
    active = set(form.fields["rules"].queryset.values_list("pk", flat=True))
    form.cites_retired = any(rule.get("id") not in active for rule in report.rules)
    return form


# The report page holds this form beside the recategorise one, whose fields share its names.
MEMBER_PREFIX = "member"


def _member_form(report, data=None):
    """The reason and the rules a decision about the reported member cites, the report's first."""
    form = DecisionForm(data, kind=DecisionKind.WARN, prefix=MEMBER_PREFIX)
    if "rules" in form.fields:
        active = set(form.fields["rules"].queryset.values_list("pk", flat=True))
        form.initial["rules"] = [rule["id"] for rule in report.rules if rule.get("id") in active]
    return form


def _report_page(request, report, *, close_form=None, note_form=None, category_form=None):
    who = described_account(report.account) if report.account else None
    lines = lines_shown(report_history(report))
    snapshots = snapshots_as_drawn(report)
    copied = {snapshot.note_id for snapshot in snapshots}
    remote = bool(report.account) and not is_local_iri(report.account)
    held = account_of(report.account) if remote else None
    local = bool(report.account) and not remote
    member = member_for_actor(report.account) if local else None
    # Whoever may open the account's page may decide about it, unless it is out of reach.
    may_decide = member is not None and may_act_on(request.user, member)
    # Asked for by the redirect that follows an action taken from this page.
    acted = report.is_open and request.GET.get("acted") == "1"
    status = 400 if any(f is not None and f.errors for f in (close_form, note_form)) else 200
    if category_form is not None and category_form.errors:
        status = 400
    return render(
        request,
        "moderation/report.html",
        {
            "report": report,
            "who": who,
            "account_copy": account_as_drawn(report),
            "account_page": account_page(who) if who and who.get("actionable") else "",
            "may_forward": remote,
            "may_moderate": remote and can(request.user, Capability.MANAGE_FEDERATION),
            "account_block": held.block if held else None,
            "held_reported": len(held_notes(held.address, report.posts)) if held else 0,
            "local_member": member,
            "may_decide": may_decide,
            "may_open_members": can(request.user, Capability.MANAGE_USERS),
            "member_form": _member_form(report) if may_decide else None,
            "held_reported_member": len(entries_named(member, report.posts)) if may_decide else 0,
            "acted": acted,
            "may_open_servers": can(request.user, Capability.MANAGE_FEDERATION),
            "others_open": open_reports_on(report),
            "snapshots": snapshots,
            # Named by the report with no copy: reported before copies were
            # kept, or kept past the time copies are.
            "uncopied": [note_id for note_id in report.posts if note_id not in copied],
            "notes": [_signed(note) for note in report.notes.all()],
            "closed_by": _handle(report.resolved_by.get_username() if report.resolved_by else ""),
            "notice": getattr(report, "notice", None),
            "mail_on": can_send(),
            "history": lines,
            "log_back": reverse("moderation_report", args=[report.pk]),
            "close_form": close_form
            or CloseForm(initial={"outcome": ReportOutcome.ACTION_TAKEN} if acted else None),
            "note_form": note_form or NoteForm(),
            "category_form": category_form or _category_form(report),
        },
        status=status,
    )


def _handle(name: str) -> str:
    return f"@{name}" if name else _("somebody")


def _signed(note):
    note.by_shown = _handle(note.by_label)
    return note


def _report(report_id) -> FediReport:
    return get_object_or_404(
        FediReport.objects.select_related("reporter", "resolved_by"), pk=report_id
    )


@staff_required(Capability.MANAGE_REPORTS)
def moderation_report(request, report_id):
    return _report_page(request, _report(report_id))


@staff_required(Capability.MANAGE_REPORTS)
@require_POST
def moderation_report_close(request, report_id):
    report = _report(report_id)
    form = CloseForm(request.POST)
    if not form.is_valid():
        return _report_page(request, report, close_form=form)
    closed = report_close(by=request.user, report=report, **form.cleaned_data)
    if closed:
        messages.success(
            request,
            ngettext("Report closed.", "%(count)d reports closed.", closed) % {"count": closed},
        )
    else:
        messages.info(request, _("That report was already closed."))
    return redirect("moderation_report", report_id=report.pk)


@staff_required(Capability.MANAGE_REPORTS)
@require_POST
def moderation_report_reopen(request, report_id):
    report = _report(report_id)
    if report_reopen(by=request.user, report=report):
        messages.success(request, _("Report reopened."))
    return redirect("moderation_report", report_id=report.pk)


@staff_required(Capability.MANAGE_REPORTS)
@require_POST
def moderation_report_category(request, report_id):
    report = _report(report_id)
    form = _category_form(report, request.POST)
    if not form.is_valid():
        return _report_page(request, report, category_form=form)
    if not report.is_open:
        messages.error(request, _("A closed report keeps its category. Reopen it first."))
    elif report_recategorise(by=request.user, report=report, **form.cleaned_data):
        messages.success(request, _("Category saved."))
    return redirect("moderation_report", report_id=report.pk)


@staff_required(Capability.MANAGE_REPORTS)
@require_POST
def moderation_report_note(request, report_id):
    report = _report(report_id)
    form = NoteForm(request.POST)
    if not form.is_valid():
        return _report_page(request, report, note_form=form)
    report_note_add(by=request.user, report=report, text=form.cleaned_data["text"])
    messages.success(request, _("Note added."))
    return redirect(reverse("moderation_report", args=[report.pk]) + "#notes")


@staff_required(Capability.MANAGE_REPORTS)
@require_POST
def moderation_report_forward(request, report_id):
    report = _report(report_id)
    if report_forward(by=request.user, report=report):
        messages.success(request, _("The report is on its way to that server."))
    else:
        messages.info(request, _("That report was already sent on, or has nowhere to go."))
    return redirect("moderation_report", report_id=report.pk)


@staff_required(Capability.MANAGE_REPORTS)
@require_POST
def moderation_report_account(request, report_id):
    """Limit or suspend the reported account, or remove the posts the report names.

    The report is left open: the page offers to close it as acted on.
    """
    report = _report(report_id)
    if not report.account or is_local_iri(report.account):
        raise Http404
    action = request.POST.get("action")
    if action == "remove_posts":
        done = report_posts_remove(by=request.user, report=report)
        said = ngettext(
            "%(count)d post is out of sight for everybody here.",
            "%(count)d posts are out of sight for everybody here.",
            done,
        ) % {"count": done}
        nothing = _("None of the posts it names is held here, or they were already out of sight.")
    elif action in FediAccountBlock.Severity.values:
        form = AccountBlockForm({"severity": action, "reason": request.POST.get("reason", "")})
        if not form.is_valid():
            messages.error(request, _("The note is too long."))
            return redirect("moderation_report", report_id=report.pk)
        # The note box on a report starts empty: left so, it keeps the block's note.
        done = account_block(
            by=request.user,
            actor_id=report.account,
            report=report,
            severity=form.cleaned_data["severity"],
            reason=form.cleaned_data["reason"] or None,
        )
        said = _("Done: the account is kept away.")
        nothing = _("Nothing changed: it was already kept that way.")
    else:
        raise Http404
    if done:
        messages.success(request, said)
        return redirect(reverse("moderation_report", args=[report.pk]) + "?acted=1")
    messages.info(request, nothing)
    return redirect("moderation_report", report_id=report.pk)


@staff_required(Capability.MANAGE_REPORTS)
@require_POST
def moderation_report_member(request, report_id):
    """Decide about the reported member, or remove the entries the report names.

    The report is left open: the page offers to close it as acted on.
    """
    report = _report(report_id)
    member = member_for_actor(report.account) if report.account else None
    if member is None or not is_local_iri(report.account):
        raise Http404
    action = request.POST.get("action", "")
    if action not in MEMBER_ACTIONS:
        raise Http404
    kind = DecisionKind.REMOVE if action == "remove_posts" else action
    form = DecisionForm(request.POST, kind=kind, prefix=MEMBER_PREFIX)
    if not form.is_valid():
        messages.error(
            request, _("The reason is too long, or a rule ticked is not one of the server's.")
        )
        return redirect("moderation_report", report_id=report.pk)
    said = {
        "warn": _("Done: the member is warned."),
        "limit": _("Done: the account is limited, and the member is told."),
        "freeze": _("Done: the account is frozen, and the member is told."),
        "suspend": _("Done: the account is suspended, and the member is told."),
    }
    reason, rules = form.cleaned_data["reason"], form.cleaned_data.get("rules", ())
    if action == "remove_posts":
        done = report_entries_remove(
            by=request.user, user=member, report=report, reason=reason, rules=rules
        )
        said["remove_posts"] = ngettext(
            "%(count)d entry is removed, and the member is told.",
            "%(count)d entries are removed, and the member is told.",
            done,
        ) % {"count": done}
        nothing = _("None of the posts it names is an entry of theirs still standing here.")
    else:
        try:
            done = member_decide(
                by=request.user,
                user=member,
                kind=kind,
                reason=reason,
                rules=rules,
                ends_at=form.ends_at,
                report=report,
            )
        except MemberLeaving:
            messages.error(request, leaving_refusal())
            return redirect("moderation_report", report_id=report.pk)
        nothing = _("Nothing changed: the account was already kept that way.")
    if done:
        messages.success(request, said[action])
        return redirect(reverse("moderation_report", args=[report.pk]) + "?acted=1")
    messages.info(request, nothing)
    return redirect("moderation_report", report_id=report.pk)
