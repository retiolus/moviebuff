"""Who on the staff is alerted to what, and how an alert learns it was dealt with."""

from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediInboxActivity, FediRemoteActor, ReportOutcome
from fedi.services.reports import file_report, take_report
from fedi.services.spam import hold
from moderation.models import Capability, DecisionKind, StaffMember
from moderation.services.alerts import alert_switches_for, settle_vanished_alerts
from moderation.services.appeals import appeal_answer, appeal_make
from moderation.services.local_accounts import member_decide
from moderation.services.reports import notice_file, report_close, report_reopen
from moderation.services.sign_ups import sign_ups_accept, sign_ups_drop, sign_ups_refuse
from moderation.services.spam import REJECT, RELEASE, held_decide
from notifications.models import Notification
from notifications.services import alert_handled
from notifications.tests.harness import a_member as a_federated_member
from users.models import Restriction
from users.selectors_sign_ups import link_hash
from users.services import ask_to_join, confirm_address, settle

from .harness import a_member, a_role, a_superuser, staff
from .test_held import a_recipient

CAROL = "https://peer.example/users/carol"
SPAMMER = "https://peer.example/users/spammer"
PASSPHRASE = "a long enough passphrase for tests"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    EMAIL_HOST="",
)
class StaffAlertTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.reports = staff("reports", a_role("Reports", 10, Capability.MANAGE_REPORTS))
        cls.doors = staff("doors", a_role("Doors", 11, Capability.MANAGE_SIGN_UPS))
        cls.members = staff(
            "members", a_role("Members", 12, Capability.MANAGE_USERS, Capability.MANAGE_APPEALS)
        )
        cls.appeals = staff("appeals", a_role("Appeals", 13, Capability.MANAGE_APPEALS))
        cls.root = a_superuser()
        cls.alice = a_federated_member("alice")
        cls.bob = a_member("bob")
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="peer.example")

    def alerted(self, kind) -> set[str]:
        return set(
            Notification.objects.filter(kind=kind).values_list("recipient__username", flat=True)
        )

    def a_report(self, reporter=None):
        return file_report(reporter=reporter or self.alice, account=CAROL)

    # --- Reports ------------------------------------------------------------

    def test_a_member_s_report_alerts_whoever_handles_reports_and_nobody_else(self):
        report = self.a_report()

        self.assertEqual(self.alerted(Notification.ALERT_REPORT), {"reports", "root"})
        row = Notification.objects.get(recipient=self.reports)
        self.assertEqual(row.subject_url, reverse("moderation_report", args=[report.pk]))
        self.assertEqual(row.actor_handle, "@carol@peer.example")
        self.assertEqual(row.actor_id, "")

    def test_a_moderator_who_reports_is_not_alerted_to_their_own_report(self):
        self.a_report(reporter=self.reports)

        self.assertEqual(self.alerted(Notification.ALERT_REPORT), {"root"})

    def test_a_report_another_server_sends_alerts_the_staff(self):
        take_report(
            {
                "id": "https://peer.example/flags/1",
                "type": "Flag",
                "object": [self.alice.fediactor.actor_id],
            },
            "https://peer.example/actor",
        )

        self.assertEqual(self.alerted(Notification.ALERT_REPORT), {"reports", "root"})

    def test_a_moderator_reported_is_not_alerted_to_the_report_about_them(self):
        reported = a_federated_member("watched")
        staff_role = a_role("More reports", 20, Capability.MANAGE_REPORTS)
        StaffMember.objects.create(user=reported, role=staff_role)

        file_report(reporter=self.alice, account=reported.fediactor.actor_id)

        self.assertEqual(self.alerted(Notification.ALERT_REPORT), {"reports", "root"})

    def test_an_account_nothing_was_read_of_is_named_by_its_address(self):
        file_report(reporter=self.alice, account="https://far.example/users/nobody")

        row = Notification.objects.get(recipient=self.reports)
        self.assertEqual(row.actor_name, "https://far.example/users/nobody")

    def test_a_report_goes_through_even_when_the_staff_cannot_be_alerted(self):
        with patch("moderation.services.alerts.alert_staff", side_effect=RuntimeError("down")):
            report = self.a_report()

        self.assertTrue(type(report).objects.filter(pk=report.pk).exists())
        self.assertFalse(self.alerted(Notification.ALERT_REPORT))

    def test_a_suspended_moderator_is_alerted_to_nothing(self):
        profile = self.reports.userprofile
        profile.restriction = Restriction.SUSPENDED
        profile.save()

        self.a_report()

        self.assertEqual(self.alerted(Notification.ALERT_REPORT), {"root"})

    def test_the_same_flag_delivered_twice_alerts_once(self):
        flag = {
            "id": "https://peer.example/flags/2",
            "type": "Flag",
            "object": [self.alice.fediactor.actor_id],
        }
        take_report(flag, "https://peer.example/actor")
        take_report(flag, "https://peer.example/actor")

        self.assertEqual(Notification.objects.filter(recipient=self.reports).count(), 1)

    def test_a_notice_from_the_public_form_alerts_the_staff(self):
        notice_file(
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

        self.assertEqual(self.alerted(Notification.ALERT_REPORT), {"reports", "root"})

    def test_a_switched_off_alert_is_not_written_for_that_member(self):
        profile = self.reports.userprofile
        profile.alert_on_report = False
        profile.save()

        self.a_report()

        self.assertEqual(self.alerted(Notification.ALERT_REPORT), {"root"})

    def test_closing_a_report_says_who_did_on_every_alert_and_reopening_takes_it_back(self):
        report = self.a_report()

        report_close(by=self.reports, report=report, outcome=ReportOutcome.NO_VIOLATION)

        rows = Notification.objects.filter(kind=Notification.ALERT_REPORT)
        self.assertEqual(
            {(row.handled_by_id, row.handled_by_label) for row in rows},
            {(self.reports.pk, "reports")},
        )
        self.assertTrue(all(row.handled_at for row in rows))

        report_reopen(by=self.root, report=report)

        self.assertFalse(rows.filter(handled_at__isnull=False).exists())

    def test_the_first_to_deal_with_it_is_the_one_named(self):
        report = self.a_report()
        report_close(by=self.reports, report=report, outcome=ReportOutcome.NO_VIOLATION)

        alert_handled(f"report:{report.pk}", by=self.root)

        self.assertEqual(
            set(
                Notification.objects.filter(kind=Notification.ALERT_REPORT).values_list(
                    "handled_by_label", flat=True
                )
            ),
            {"reports"},
        )

    # --- Sign-ups -----------------------------------------------------------

    def ask(self, username="newbie", **extra):
        return ask_to_join(
            username=username, email=f"{username}@example.org", raw_password=PASSPHRASE, **extra
        )

    def test_a_sign_up_left_for_a_moderator_alerts_whoever_answers_them(self):
        asked = self.ask()

        self.assertEqual(self.alerted(Notification.ALERT_SIGN_UP), {"doors", "root"})
        row = Notification.objects.get(recipient=self.doors)
        self.assertEqual(row.actor_name, "newbie")
        self.assertEqual(row.ap_id, f"moviebuff:alert:sign_up:{asked.pk}")

    def test_a_sign_up_is_not_alerted_until_its_address_is_confirmed(self):
        with (
            override_settings(EMAIL_HOST="smtp.example.org"),
            patch("users.services._write_the_link"),
        ):
            asked = self.ask()
            self.assertFalse(self.alerted(Notification.ALERT_SIGN_UP))

            asked.confirm_token_hash = link_hash("the-token")
            asked.save(update_fields=["confirm_token_hash"])
            confirm_address("the-token")

        self.assertEqual(self.alerted(Notification.ALERT_SIGN_UP), {"doors", "root"})

    def test_each_answer_to_a_sign_up_says_who_gave_it(self):
        for n, answer in enumerate((sign_ups_accept, sign_ups_refuse, sign_ups_drop)):
            with self.subTest(answer=answer.__name__):
                Notification.objects.all().delete()
                asked = self.ask(username=f"newbie{n}")

                answer(by=self.doors, requests=[asked])

                self.assertEqual(
                    set(Notification.objects.values_list("handled_by_label", flat=True)),
                    {"doors"},
                )

    # --- Members let in by nobody -------------------------------------------

    def test_somebody_joining_without_approval_alerts_whoever_manages_members(self):
        member = settle(self.ask(needs_approval=False))

        self.assertEqual(self.alerted(Notification.ALERT_JOINED), {"members", "root"})
        row = Notification.objects.get(recipient=self.members)
        self.assertEqual(
            row.subject_url, reverse("moderation_local_account", args=[member.username])
        )

    def test_a_member_a_moderator_let_in_raises_no_such_alert(self):
        asked = self.ask()

        sign_ups_accept(by=self.doors, requests=[asked])

        self.assertFalse(self.alerted(Notification.ALERT_JOINED))

    # --- Appeals ------------------------------------------------------------

    def test_an_appeal_alerts_whoever_may_answer_it_not_whoever_decided(self):
        decision = member_decide(by=self.members, user=self.alice, kind=DecisionKind.WARN)

        appeal = appeal_make(user=self.alice, decision_id=decision.pk, text="Not me.")

        self.assertEqual(self.alerted(Notification.ALERT_APPEAL), {"appeals", "root"})
        row = Notification.objects.get(recipient=self.appeals, kind=Notification.ALERT_APPEAL)
        self.assertEqual(row.subject_url, reverse("moderation_appeal", args=[appeal.pk]))

        appeal_answer(by=self.appeals, appeal=appeal, accept=False)

        self.assertEqual(
            set(
                Notification.objects.filter(kind=Notification.ALERT_APPEAL).values_list(
                    "handled_by_label", flat=True
                )
            ),
            {"appeals"},
        )

    # --- Held mentions ------------------------------------------------------

    def held_delivery(self, recipient):
        rec = FediInboxActivity.objects.create(
            actor=a_recipient(recipient),
            body='{"type": "Create"}',
            status=FediInboxActivity.RECEIVED,
        )
        hold(
            rec,
            ["mentions"],
            {"id": SPAMMER, "preferredUsername": "spammer", "name": "Spam Bot"},
            "https://peer.example/notes/9",
        )
        return rec

    def test_a_held_mention_alerts_whoever_handles_reports_once_per_note(self):
        for name in ("ann", "ben", "cat"):
            self.held_delivery(name)

        self.assertEqual(self.alerted(Notification.ALERT_HELD), {"reports", "root"})
        self.assertEqual(Notification.objects.filter(recipient=self.reports).count(), 1)
        self.assertEqual(
            Notification.objects.get(recipient=self.reports).actor_handle,
            "@spammer@peer.example",
        )

    def test_releasing_a_held_mention_says_who_did(self):
        rec = self.held_delivery("ann")

        held_decide(by=self.reports, notes=[str(rec.pk)], action=RELEASE)

        self.assertEqual(
            set(
                Notification.objects.filter(kind=Notification.ALERT_HELD).values_list(
                    "handled_by_label", flat=True
                )
            ),
            {"reports"},
        )

    def test_a_note_held_again_after_it_was_answered_is_alerted_afresh(self):
        rec = self.held_delivery("ann")
        held_decide(by=self.reports, notes=[str(rec.pk)], action=REJECT)

        self.held_delivery("ann")

        rows = Notification.objects.filter(recipient=self.root, kind=Notification.ALERT_HELD)
        self.assertEqual(rows.count(), 1)
        self.assertIsNone(rows.get().handled_at)

    # --- What went away with nobody dealing with it -----------------------

    def test_what_went_away_unanswered_is_settled_and_what_waits_is_not(self):
        waiting = self.ask(username="waiting")
        gone = self.ask(username="gone")
        rec = self.held_delivery("ann")
        report = self.a_report()
        gone_key = f"moviebuff:alert:sign_up:{gone.pk}"
        gone.delete()
        rec.delete()

        settle_vanished_alerts()

        handled = set(
            Notification.objects.filter(recipient=self.root, handled_at__isnull=False).values_list(
                "object_id", flat=True
            )
        )
        self.assertIn(gone_key, handled)
        self.assertEqual(len([key for key in handled if ":held:" in key]), 1)
        self.assertNotIn(f"moviebuff:alert:sign_up:{waiting.pk}", handled)
        self.assertNotIn(f"moviebuff:alert:report:{report.pk}", handled)
        self.assertEqual(
            set(
                Notification.objects.filter(handled_at__isnull=False).values_list(
                    "handled_by_label", flat=True
                )
            ),
            {""},
        )

    # --- Settings ---------------------------------------------------------

    def test_each_member_is_offered_the_switches_of_the_alerts_their_role_receives(self):
        self.assertEqual(alert_switches_for(self.reports), {"alert_on_report", "alert_on_held"})
        self.assertEqual(alert_switches_for(self.members), {"alert_on_joined", "alert_on_appeal"})
        self.assertEqual(len(alert_switches_for(self.root)), 7)
        self.assertEqual(alert_switches_for(self.bob), frozenset())

    def test_an_inactive_superuser_is_alerted_to_nothing(self):
        self.root.is_active = False
        self.root.save()

        self.a_report()

        self.assertEqual(self.alerted(Notification.ALERT_REPORT), {"reports"})
