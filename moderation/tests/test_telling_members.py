"""What a decision and a closed report put in a member's notifications."""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediRemoteActor, ReportOrigin, ReportOutcome
from fedi.services.reports import file_report
from moderation.models import AccountDecision, Capability, DecisionKind
from moderation.services.local_accounts import decide, member_decide
from moderation.services.reports import notice_file, report_close, report_reopen
from notifications.alerts import ALERT_KINDS
from notifications.models import Notification
from notifications.tests.harness import a_member as a_federated_member

from .harness import a_role, staff

CAROL = "https://peer.example/users/carol"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TellingMembersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.mod = staff(
            "mod", a_role("Mods", 10, Capability.MANAGE_USERS, Capability.MANAGE_REPORTS)
        )
        cls.alice = a_federated_member("alice")
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="peer.example")

    def members_told(self):
        """Whether any member was told how a report ended; the staff's alerts are not that."""
        return Notification.objects.exclude(kind__in=ALERT_KINDS).exists()

    def told(self, kind, member=None):
        return Notification.objects.filter(recipient=member or self.alice, kind=kind)

    def a_report(self, **extra):
        return file_report(reporter=self.alice, account=CAROL, **extra)

    def test_a_decision_tells_the_member_what_kind_it_was_and_where_to_read_why(self):
        decision = member_decide(by=self.mod, user=self.alice, kind=DecisionKind.LIMIT)

        row = self.told(Notification.DECISION).get()
        self.assertEqual(row.subject_text, "limit")
        self.assertEqual(row.subject_url, reverse("account_standing"))
        self.assertEqual(row.ap_id, f"moviebuff:decision:{decision.pk}")
        self.assertEqual(row.actor_id, "")

    def test_each_decision_is_told_once_of_its_own(self):
        member_decide(by=self.mod, user=self.alice, kind=DecisionKind.WARN)
        member_decide(by=self.mod, user=self.alice, kind=DecisionKind.WARN)

        self.assertEqual(self.told(Notification.DECISION).count(), 2)

    def test_a_decision_that_changes_nothing_tells_nobody(self):
        self.assertIsNone(member_decide(by=self.mod, user=self.alice, kind=DecisionKind.LIFT))

        self.assertFalse(self.members_told())
        self.assertFalse(AccountDecision.objects.exists())

    def test_the_clock_deciding_still_tells_the_member(self):
        decide(by=None, user=self.alice, kind=DecisionKind.LIFT, reason="", rules=())

        self.assertEqual(self.told(Notification.DECISION).get().subject_text, "lift")

    def test_a_members_report_closing_tells_the_reporter_the_outcome(self):
        report = self.a_report()

        report_close(by=self.mod, report=report, outcome=ReportOutcome.NO_VIOLATION)

        row = self.told(Notification.OUTCOME).get()
        self.assertEqual(row.subject_text, "no_violation")
        self.assertEqual(row.subject_url, reverse("notifications"))
        self.assertEqual(row.actor_id, "")

    def test_closing_a_closed_report_again_tells_nothing_more(self):
        report = self.a_report()
        report_close(by=self.mod, report=report, outcome=ReportOutcome.ACTION_TAKEN)

        report_close(by=self.mod, report=report, outcome=ReportOutcome.ACTION_TAKEN)

        self.assertEqual(self.told(Notification.OUTCOME).count(), 1)

    def test_a_reopened_report_closing_again_is_told_again(self):
        report = self.a_report()
        report_close(by=self.mod, report=report, outcome=ReportOutcome.NO_VIOLATION)
        report_reopen(by=self.mod, report=report)

        # The closing's own second names the event: a later one is another event.
        later = timezone.now() + timedelta(minutes=5)
        with patch("moderation.services.reports.timezone.now", return_value=later):
            report_close(by=self.mod, report=report, outcome=ReportOutcome.ACTION_TAKEN)

        self.assertEqual(
            list(
                self.told(Notification.OUTCOME)
                .order_by("pk")
                .values_list("subject_text", flat=True)
            ),
            ["no_violation", "action_taken"],
        )

    def test_a_report_closed_without_the_others_tells_only_its_own_reporter(self):
        bob = a_federated_member("bob")
        mine = self.a_report()
        theirs = file_report(reporter=bob, account=CAROL)

        report_close(by=self.mod, report=mine, outcome=ReportOutcome.ACTION_TAKEN)
        report_close(
            by=self.mod, report=theirs, outcome=ReportOutcome.NO_VIOLATION, with_the_others=True
        )

        self.assertEqual(self.told(Notification.OUTCOME).get().subject_text, "action_taken")
        self.assertEqual(self.told(Notification.OUTCOME, bob).get().subject_text, "no_violation")

    def test_a_report_from_a_peer_tells_nobody_here(self):
        report = file_report(reporter=None, account=CAROL, origin=ReportOrigin.SERVER)

        report_close(by=self.mod, report=report, outcome=ReportOutcome.ACTION_TAKEN)

        self.assertFalse(self.members_told())

    def test_a_public_notice_tells_no_member(self):
        notice = notice_file(
            account=CAROL,
            posts=[],
            locations=[],
            category="other",
            rules=(),
            explanation="spam",
            name="Dan",
            email="dan@example.com",
            child_abuse=False,
            language="en",
        )

        report_close(by=self.mod, report=notice.report, outcome=ReportOutcome.ACTION_TAKEN)

        self.assertFalse(self.members_told())

    def test_a_report_whose_reporter_has_left_tells_nobody(self):
        report = self.a_report()
        self.alice.delete()
        report.refresh_from_db()

        report_close(by=self.mod, report=report, outcome=ReportOutcome.ACTION_TAKEN)

        self.assertFalse(self.members_told())
