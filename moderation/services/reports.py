"""What the staff does with reports, each step logged, and the notices of the public form.

A report is closed with how it ended: action taken, or no violation found.
Whoever sent it through the public form is told as soon as it is, at their
private address and by e-mail when the server can send it, as the Digital
Services Act asks (art. 16(5)). A member who reported is told in their
notifications, with the outcome and nothing of what the moderators did.
"""

import secrets
from collections.abc import Iterable
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy

from fedi.models import FediReport, ReportCategory, ReportOrigin, ReportOutcome
from fedi.services.reports import (
    anonymise_old_reports,
    file_report,
    forget_old_copies,
    pass_on,
)
from fedi.utils import absolute_url
from moviebuff.logs import log_evt
from moviebuff.mail import send_later
from notifications.models import Notification
from notifications.services import alert_handled, alert_reopened, tell_member

from ..access import can
from ..models import Capability, ModerationAction, Notice, ReportNote, ServerRule
from .alerts import report_key
from .log import record

# How long the copies of reported posts are kept once their report is closed:
# long enough to answer a member who contests the decision.
DEFAULT_EVIDENCE_DAYS = 183
# How long a closed report keeps who sent it and whom it was about.
DEFAULT_REPORT_DAYS = 3 * 365


def label_of(report: FediReport) -> str:
    """How the log names the account a report is about."""
    return report.account_shown["handle"] or report.account


def cited(rules: Iterable[ServerRule]) -> list[dict]:
    """The rules a report cites, as they read now: what it keeps of them."""
    return [{"id": rule.pk, "text": rule.text} for rule in rules]


def _may_handle(by) -> None:
    if not can(by, Capability.MANAGE_REPORTS):
        raise PermissionDenied


def _locked(report: FediReport) -> FediReport:
    return FediReport.objects.select_for_update().get(pk=report.pk)


@transaction.atomic
def report_close(
    *, by, report: FediReport, outcome: str, note: str = "", with_the_others: bool = False
) -> int:
    """Close ``report`` with ``outcome``; with ``with_the_others``, every open one on its account.

    ``note`` goes on ``report`` for the other moderators. Returns how many
    reports were still open and are now closed.
    """
    _may_handle(by)
    if outcome not in ReportOutcome.values:
        raise ValueError(f"Unknown outcome {outcome!r}")
    if with_the_others and report.account:
        # One query, in the order every close takes its locks, so that two
        # moderators closing overlapping sets wait for each other rather than
        # deadlock.
        reports = list(
            FediReport.objects.select_for_update()
            .filter(Q(pk=report.pk) | Q(account=report.account, resolved_at__isnull=True))
            .order_by("pk")
        )
        report = next(each for each in reports if each.pk == report.pk)
    else:
        report = _locked(report)
        reports = [report]
    closed = _close(by=by, reports=reports, outcome=outcome)
    if note.strip():
        report_note_add(by=by, report=report, text=note)
    return closed


@transaction.atomic
def reports_close(*, by, reports: Iterable[FediReport], outcome: str) -> int:
    """Close each of ``reports`` still open with the same ``outcome``. Returns how many."""
    _may_handle(by)
    if outcome not in ReportOutcome.values:
        raise ValueError(f"Unknown outcome {outcome!r}")
    locked = list(
        FediReport.objects.select_for_update()
        .filter(pk__in=[report.pk for report in reports])
        .order_by("pk")
    )
    return _close(by=by, reports=locked, outcome=outcome)


def _close(*, by, reports: list[FediReport], outcome: str) -> int:
    now = timezone.now()
    closed = 0
    for report in reports:
        if not report.is_open:
            continue
        report.resolved_at, report.resolved_by, report.outcome = now, by, outcome
        report.save(update_fields=["resolved_at", "resolved_by", "outcome"])
        record(
            by=by,
            kind=ModerationAction.Kind.REPORT_CLOSED,
            target_label=label_of(report),
            target_ref=f"report:{report.pk}",
            data={"outcome": outcome},
        )
        _tell_the_sender(report)
        _tell_the_member(report)
        alert_handled(report_key(report), by=by)
        closed += 1
    return closed


@transaction.atomic
def report_reopen(*, by, report: FediReport) -> bool:
    """Open a closed report again. Returns whether it was closed."""
    _may_handle(by)
    report = _locked(report)
    if report.is_open:
        return False
    before = report.outcome
    report.resolved_at, report.resolved_by, report.outcome = None, None, ""
    report.save(update_fields=["resolved_at", "resolved_by", "outcome"])
    # The decision it was told of no longer stands: the next one is told afresh.
    Notice.objects.filter(report=report).update(decision_sent_at=None)
    record(
        by=by,
        kind=ModerationAction.Kind.REPORT_REOPENED,
        target_label=label_of(report),
        target_ref=f"report:{report.pk}",
        data={"outcome": before} if before else {},
    )
    alert_reopened(report_key(report))
    return True


@transaction.atomic
def report_recategorise(
    *, by, report: FediReport, category: str, rules: Iterable[ServerRule] = ()
) -> bool:
    """Say what an open report is about. Returns whether anything changed.

    The rules are cited as they read now, as a member citing them would.
    """
    _may_handle(by)
    report = _locked(report)
    if not report.is_open:
        return False
    if category not in ReportCategory.values:
        raise ValueError(f"Unknown category {category!r}")
    new_rules = cited(rules) if category == ReportCategory.VIOLATION else []
    if category == ReportCategory.VIOLATION:
        # A rule retired since it was cited has no box to tick again, and is
        # still what the report said was broken.
        active = set(
            ServerRule.objects.filter(retired_at__isnull=True).values_list("pk", flat=True)
        )
        new_ids = {rule["id"] for rule in new_rules}
        new_rules = [
            rule
            for rule in report.rules
            if rule.get("id") not in active and rule.get("id") not in new_ids
        ] + new_rules
    old_ids = [rule.get("id") for rule in report.rules]
    new_ids = [rule["id"] for rule in new_rules]
    if (report.category, old_ids) == (category, new_ids):
        return False
    data = {}
    if report.category != category:
        data["category"] = [report.category, category]
    if old_ids != new_ids:
        data["rules"] = [old_ids, new_ids]
    # A rule cited again keeps the wording it was first cited in.
    kept = {rule.get("id"): rule for rule in report.rules}
    report.category = category
    report.rules = [kept.get(rule["id"], rule) for rule in new_rules]
    report.save(update_fields=["category", "rules"])
    record(
        by=by,
        kind=ModerationAction.Kind.REPORT_CHANGED,
        target_label=label_of(report),
        target_ref=f"report:{report.pk}",
        data=data,
    )
    return True


def report_note_add(*, by, report: FediReport, text: str) -> ReportNote:
    """Write a note on ``report`` for the other moderators."""
    _may_handle(by)
    note = ReportNote(report=report, by=by, by_label=by.get_username(), text=text.strip())
    note.full_clean()
    note.save()
    return note


@transaction.atomic
def report_forward(*, by, report: FediReport) -> bool:
    """Send ``report`` on to the reported account's server. Returns whether it goes.

    Once: a report already on its way or delivered is not sent again.
    """
    _may_handle(by)
    report = _locked(report)
    if not pass_on(report):
        return False
    record(
        by=by,
        kind=ModerationAction.Kind.REPORT_FORWARDED,
        target_label=label_of(report),
        target_ref=f"report:{report.pk}",
    )
    return True


@transaction.atomic
def notice_file(
    *,
    account: str,
    posts: list[str],
    locations: list[str],
    category: str,
    rules: Iterable[ServerRule],
    explanation: str,
    name: str,
    email: str,
    child_abuse: bool,
    language: str,
) -> Notice:
    """Put a notice from the public form before the moderators and tell its sender it came."""
    report = file_report(
        reporter=None,
        origin=ReportOrigin.NOTICE,
        account=account,
        posts=posts,
        comment=explanation,
        category=category,
        rules=cited(rules),
    )
    notice = Notice(
        report=report,
        name=name.strip(),
        email=email.strip(),
        language=language,
        child_abuse=child_abuse,
        locations=locations,
        token=secrets.token_urlsafe(32),
    )
    notice.full_clean(exclude=["report"])
    notice.save()
    _write_to_the_sender(notice, "receipt")
    return notice


def _write_to_the_sender(notice: Notice, kind: str) -> None:
    from ..tasks import notice_mailed

    template = "notice_received" if kind == "receipt" else "notice_decided"
    send_later(
        to=notice.email,
        template=f"moderation/mail/{template}",
        context=_letter(notice),
        language=notice.language,
        purpose=f"notice.{kind}",
        then=notice_mailed.s(notice.pk, kind),
    )


def mark_notice_mailed(notice_pk: int, *, kind: str, sent: bool) -> None:
    """Write on a notice when its sender's mail server took a message, once it did."""
    if sent:
        field = "receipt_sent_at" if kind == "receipt" else "decision_sent_at"
        Notice.objects.filter(pk=notice_pk).update(**{field: timezone.now()})


def notice_page(notice: Notice) -> str:
    return absolute_url(reverse("about_report_status", args=[notice.token]))


def _letter(notice: Notice) -> dict:
    from ..selectors import instance_info

    return {
        "notice": notice,
        "report": notice.report,
        "link": notice_page(notice),
        "server": settings.ACTIVITYPUB_DOMAIN.removeprefix("https://"),
        "info": instance_info(),
        "outcome": outcome_for_the_sender(notice.report),
    }


def _tell_the_sender(report: FediReport) -> None:
    """Write to whoever sent ``report`` through the public form that it was decided."""
    notice = getattr(report, "notice", None) if report.origin == ReportOrigin.NOTICE else None
    if notice is None or not notice.token:
        return
    _write_to_the_sender(notice, "decision")


def _tell_the_member(report: FediReport) -> None:
    """Tell the member who sent ``report`` from this server how it ended.

    The closing's moment is in the key: a report reopened and closed again is
    told again, while the same closing never is twice. A peer's Flag and a
    public notice have no member to tell here.
    """
    if report.origin != ReportOrigin.MEMBER or report.reporter is None:
        return
    tell_member(
        report.reporter,
        kind=Notification.OUTCOME,
        key=f"report:{report.pk}:{int(report.resolved_at.timestamp())}",
        url=reverse("notifications"),
        detail=report.outcome or "",
    )


def outcome_for_the_sender(report: FediReport) -> str:
    """Say how a report ended, in the words its sender is told, in the language read then."""
    if report.outcome == ReportOutcome.ACTION_TAKEN:
        return gettext_lazy(
            "The moderators found that what you reported breaks the law or this server's "
            "rules, and acted on it."
        )
    if report.outcome == ReportOutcome.NO_VIOLATION:
        return gettext_lazy(
            "The moderators looked at what you reported and found that it breaks neither "
            "the law nor this server's rules, so they took no action."
        )
    return gettext_lazy("The moderators have dealt with what you reported.")


def age_reports(*, now=None) -> dict:
    """Forget, past their time, the copies of reported posts and who closed reports involved.

    The copies go some months after their report is closed; the names, the
    words and the addresses after some years, leaving what a count needs.
    Open reports keep everything, however old.
    """
    now = now or timezone.now()
    evidence_days = getattr(settings, "MODERATION_EVIDENCE_RETENTION_DAYS", DEFAULT_EVIDENCE_DAYS)
    report_days = getattr(settings, "MODERATION_REPORT_RETENTION_DAYS", DEFAULT_REPORT_DAYS)
    copies = forget_old_copies(closed_before=now - timedelta(days=evidence_days))
    long_ago = now - timedelta(days=report_days)
    with transaction.atomic():
        notes = (
            ReportNote.objects.filter(report__resolved_at__lt=long_ago)
            .exclude(by__isnull=True, by_label="", text="")
            .update(by=None, by_label="", text="")
        )
        notices = (
            Notice.objects.filter(report__resolved_at__lt=long_ago)
            .exclude(name="", email="", token="", locations=[])
            .update(name="", email="", token="", locations=[])
        )
        reports = anonymise_old_reports(closed_before=long_ago)
    aged = {"copies": copies, "notes": notes, "notices": notices, "reports": reports}
    if any(aged.values()):
        log_evt("moderation.reports.aged", **aged)
    return aged
