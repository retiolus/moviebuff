"""What closed reports let go of, and when."""

from datetime import timedelta

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediRemoteActor, FediReport, FediReportedPost, ReportOrigin
from fedi.services.reports import file_report
from moderation.models import Notice, ReportNote
from moderation.services.reports import age_reports

from .harness import a_member

CAROL = "https://peer.example/users/carol"


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class AgeingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="peer.example")

    def closed_report(self, days_ago: int, **extra) -> FediReport:
        report = file_report(
            reporter=self.alice,
            account=CAROL,
            posts=["https://peer.example/notes/1"],
            comment="Rude",
            **extra,
        )
        FediReport.objects.filter(pk=report.pk).update(
            resolved_at=timezone.now() - timedelta(days=days_ago), outcome="no_violation"
        )
        return report

    def test_the_copies_of_posts_go_six_months_after_the_report_closed(self):
        recent, old = self.closed_report(30), self.closed_report(200)
        still_open = file_report(
            reporter=self.alice, account=CAROL, posts=["https://peer.example/notes/2"]
        )
        FediReport.objects.filter(pk=still_open.pk).update(
            created_at=timezone.now() - timedelta(days=2000)
        )

        aged = age_reports()

        self.assertEqual(aged["copies"], 1)
        self.assertTrue(FediReportedPost.objects.filter(report=recent).exists())
        self.assertFalse(FediReportedPost.objects.filter(report=old).exists())
        self.assertTrue(FediReportedPost.objects.filter(report=still_open).exists())

    def test_after_three_years_a_report_keeps_only_what_a_count_needs(self):
        report = self.closed_report(3 * 365 + 1, origin=ReportOrigin.NOTICE)
        ReportNote.objects.create(report=report, by=self.alice, by_label="alice", text="Hm")
        Notice.objects.create(
            report=report, name="Ann", email="ann@example.org", token="t", locations=["x"]
        )

        aged = age_reports()

        report.refresh_from_db()
        self.assertEqual((report.account, report.comment, report.reporter), ("", "", None))
        self.assertEqual((report.account_copy, report.posts), ({}, []))
        self.assertEqual((report.origin, report.outcome), ("notice", "no_violation"))
        note = ReportNote.objects.get()
        self.assertEqual((note.text, note.by_label, note.by), ("", "", None))
        notice = Notice.objects.get()
        self.assertEqual((notice.name, notice.email, notice.token), ("", "", ""))
        self.assertEqual(aged["reports"], 1)
        self.assertEqual(age_reports()["reports"], 0)

    @override_settings(MODERATION_EVIDENCE_RETENTION_DAYS=0, MODERATION_REPORT_RETENTION_DAYS=0)
    def test_the_terms_are_settings_read_when_it_runs(self):
        self.closed_report(1)

        aged = age_reports()

        self.assertEqual((aged["copies"], aged["reports"]), (1, 1))

    def test_it_runs_every_night(self):
        entry = settings.CELERY_BEAT_SCHEDULE["age-old-reports"]

        self.assertEqual(entry["task"], "moderation.tasks.age_old_reports")
