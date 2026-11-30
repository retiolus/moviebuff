"""A report about a member of this server: what the moderators do about them from its page."""

import re

from django.urls import reverse
from django.utils import timezone

from fedi.models import FediReport, ReportCategory
from fedi.services.reports import file_report
from moderation.models import AccountDecision, Capability, DecisionKind, ModerationAction
from movies.models import Movie
from movies.tests.factories import logged
from notifications.tests.harness import a_member as a_federated_member

from .harness import a_role, a_superuser, staff
from .test_accounts_local import LocalAccountsTestCase

Kind = ModerationAction.Kind


class ReportAboutAMemberTests(LocalAccountsTestCase):
    def setUp(self):
        super().setUp()
        self.reporter = a_federated_member("bob")
        film = Movie.objects.create(tmdb_id=1, title="Dune", overview="")
        self.entry = logged(user=self.alice, movie=film, watched_date=timezone.now(), review="Rude")
        self.entry.refresh_from_db()
        self.report = self.file_about(self.alice, [self.entry.ap_object_id])

    def file_about(self, member, posts=()):
        return file_report(
            reporter=self.reporter,
            account=member.fediactor.actor_id,
            posts=posts,
            category=ReportCategory.VIOLATION,
            rules=[{"id": self.rule.pk, "text": self.rule.text}],
        )

    def page_url(self, report=None):
        return reverse("moderation_report", args=[(report or self.report).pk])

    def act_url(self, report=None):
        return reverse("moderation_report_member", args=[(report or self.report).pk])

    def act(self, action, report=None, **fields):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                self.act_url(report),
                {"action": action, **{f"member-{name}": value for name, value in fields.items()}},
            )

    def test_the_page_offers_the_decisions_with_the_reports_rules_ticked(self):
        page = self.client.get(self.page_url())

        self.assertContains(page, "What to do about the member")
        self.assertContains(page, self.act_url())
        self.assertContains(page, reverse("moderation_local_account", args=["alice"]))
        self.assertContains(page, f'value="{self.rule.pk}" class="form-check-input" id=')
        self.assertContains(page, "checked")
        self.assertContains(page, "Remove the reported post")

    def test_no_two_checkboxes_on_the_page_share_an_id(self):
        page = self.client.get(self.page_url()).content.decode()

        ids = re.findall(r'<input[^>]* id="([^"]+)"', page)
        self.assertGreater(len([i for i in ids if "rules" in i]), 2)
        self.assertEqual(sorted(ids), sorted(set(ids)))
        self.assertIn('for="id_member-rules_0"', page)

    def test_it_offers_nothing_to_staff_who_may_not_decide_about_members(self):
        self.client.force_login(staff("reader", a_role("Reader", 5, Capability.MANAGE_REPORTS)))

        page = self.client.get(self.page_url())

        self.assertNotContains(page, "What to do about the member")
        self.assertEqual(self.act("warn").status_code, 403)
        self.assertFalse(AccountDecision.objects.exists())

    def test_it_offers_nothing_for_a_member_out_of_reach(self):
        report = self.file_about(a_superuser("root"))

        self.assertNotContains(self.client.get(self.page_url(report)), "What to do about")
        self.assertEqual(self.act("warn", report).status_code, 403)

    def test_each_decision_carries_the_report_and_leaves_it_open_for_the_moderator_to_close(self):
        for action, log_kind in (
            ("warn", Kind.ACCOUNT_WARNED),
            ("limit", Kind.ACCOUNT_LIMITED),
            ("freeze", Kind.ACCOUNT_FROZEN),
            ("suspend", Kind.ACCOUNT_SUSPENDED),
        ):
            with self.subTest(action=action):
                member = a_federated_member(f"member-{action}")
                report = self.file_about(member)

                done = self.act(action, report, reason="See report.", rules=[self.rule.pk])

                self.assertRedirects(
                    done, self.page_url(report) + "?acted=1", fetch_redirect_response=False
                )
                decision = AccountDecision.objects.get(member=member)
                self.assertEqual(decision.kind, action)
                self.assertEqual(decision.report, report)
                self.assertEqual(decision.rules, [{"id": self.rule.pk, "text": "Be kind"}])
                line = self.log(log_kind).get(target_ref=f"user:{member.pk}")
                self.assertEqual(line.data["report"], report.pk)
                report.refresh_from_db()
                self.assertTrue(report.is_open)

    def test_after_acting_the_page_offers_to_close_the_report_as_action_taken(self):
        self.act("warn")

        page = self.client.get(self.page_url() + "?acted=1")

        self.assertContains(page, "You can close the report as")
        self.assertContains(page, "warned")

    def test_removing_the_reported_posts_takes_them_down_once_and_skips_the_rest(self):
        report = self.file_about(
            self.alice, [self.entry.ap_object_id, "https://example.com/notes/nothing-here"]
        )

        done = self.act("remove_posts", report, reason="Rude.")

        self.assertRedirects(
            done, self.page_url(report) + "?acted=1", fetch_redirect_response=False
        )
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.ap_object_id, "")
        self.act("remove_posts", report, reason="Rude.")
        decision = AccountDecision.objects.get(kind=DecisionKind.REMOVE)
        self.assertEqual((decision.report, decision.entry["title"]), (report, "Dune"))
        line = self.log(Kind.ENTRY_REMOVED).get()
        self.assertEqual(line.data["report"], report.pk)
        report.refresh_from_db()
        self.assertTrue(report.is_open)

    def test_removing_when_no_reported_post_is_an_entry_changes_nothing_and_says_so(self):
        report = self.file_about(self.alice, ["https://example.com/notes/nothing-here"])

        done = self.act("remove_posts", report)

        self.assertRedirects(done, self.page_url(report), fetch_redirect_response=False)
        self.assertFalse(AccountDecision.objects.exists())

    def test_what_was_done_from_the_report_is_in_its_history(self):
        self.act("freeze", reason="Cool off.")

        self.assertContains(self.client.get(self.page_url()), "froze")

    def test_a_too_long_reason_or_an_unknown_action_is_refused(self):
        self.assertEqual(self.act("ban").status_code, 404)
        refused = self.act("warn", reason="x" * 2001)

        self.assertRedirects(refused, self.page_url(), fetch_redirect_response=False)
        self.assertFalse(AccountDecision.objects.exists())

    def test_closing_the_report_stays_the_moderators_own_step(self):
        self.act("warn")

        closed = self.client.post(
            reverse("moderation_report_close", args=[self.report.pk]),
            {"outcome": "action_taken"},
        )

        self.assertEqual(closed.status_code, 302)
        self.assertFalse(FediReport.objects.get(pk=self.report.pk).is_open)
