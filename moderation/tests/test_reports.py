"""Reports, for whoever handles them: the queue, one report, and what is done with it."""

from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from fedi.models import (
    FediRemoteActor,
    FediReport,
    FediReportedPost,
    ForwardState,
    ReportCategory,
    ReportOrigin,
    ReportOutcome,
)
from fedi.services.reports import file_report
from fedi.tests.test_peer_dates import PAST_ANY_DATABASE, UNKEEPABLE
from fedi.tests.test_peer_links import HOSTILE, links_in, scheme_a_browser_reads
from moderation.models import Capability, ModerationAction, ReportNote
from moderation.services.instance import rule_create, rule_retire, rule_update
from moderation.services.reports import (
    report_close,
    report_forward,
    report_recategorise,
    report_reopen,
    reports_close,
)

from .harness import a_member, a_role, staff
from .test_report_form import a_peer_post

CAROL = "https://peer.example/users/carol"
DAN = "https://other.example/users/dan"


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ReportsTestCase(TestCase):
    def setUp(self):
        self.handler = staff("handler", a_role("Handlers", 10, Capability.MANAGE_REPORTS))
        self.alice = a_member("alice")
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="peer.example")
        FediRemoteActor.objects.create(id=DAN, username="dan", host="other.example")

    def a_report(self, account=CAROL, **extra):
        return file_report(reporter=self.alice, account=account, **extra)


class QueueTests(ReportsTestCase):
    def test_open_reports_come_oldest_first_unless_asked_with_the_others_on_the_account(self):
        first = self.a_report(comment="First")
        self.a_report(comment="Second")
        self.a_report(account=DAN, comment="Third")
        self.client.force_login(self.handler)

        page = self.client.get(reverse("moderation_reports"))

        shown = list(page.context["reports"])
        self.assertEqual(shown[0], first)
        self.assertEqual(shown[0].others_open, 1)
        self.assertContains(page, "1 other open report on this account")

        def order(**asked):
            return list(self.client.get(reverse("moderation_reports"), asked).context["reports"])

        self.assertEqual(order(sort="newest"), shown[::-1])
        self.assertEqual(order(sort="nonsense"), shown)
        self.assertEqual(order(state="all", sort="oldest"), shown)
        self.assertEqual(order(state="all"), shown[::-1])
        # The order a status is read in by default is sent as no value, so that changing the
        # status in the same form brings that status's own order.
        self.assertEqual(order(state="all", sort=""), shown[::-1])
        self.assertContains(page, '<option value="" selected>Oldest first</option>', html=True)
        self.assertContains(page, '<option value="newest">Newest first</option>', html=True)

    def test_the_queue_narrows_to_where_a_report_came_from_and_whose_account(self):
        self.a_report(category=ReportCategory.SPAM)
        self.a_report(account=DAN)
        self.client.force_login(self.handler)

        def shown(**asked):
            page = self.client.get(reverse("moderation_reports"), asked)
            return {report.account for report in page.context["reports"]}

        self.assertEqual(shown(category="spam"), {CAROL})
        self.assertEqual(shown(server="other.example"), {DAN})
        self.assertEqual(shown(account=CAROL), {CAROL})
        self.assertEqual(shown(place="here"), set())
        self.assertEqual(shown(origin="notice"), set())
        self.assertEqual(shown(category="nonsense", place="nowhere"), {CAROL, DAN})

    def test_a_closed_report_leaves_the_open_queue(self):
        report = self.a_report()
        report_close(by=self.handler, report=report, outcome=ReportOutcome.NO_VIOLATION)
        self.client.force_login(self.handler)

        self.assertEqual(
            list(self.client.get(reverse("moderation_reports")).context["reports"]), []
        )
        closed = self.client.get(reverse("moderation_reports"), {"state": "closed"})
        self.assertEqual(list(closed.context["reports"]), [report])

    def test_reading_the_queue_costs_the_same_however_long_it_is(self):
        self.a_report()
        self.client.force_login(self.handler)
        self.client.get(reverse("moderation_reports"))
        with CaptureQueriesContext(connection) as few:
            self.client.get(reverse("moderation_reports"))
        for n in range(12):
            self.a_report(account=DAN if n % 2 else CAROL, posts=[f"https://peer.example/n/{n}"])
        with CaptureQueriesContext(connection) as many:
            self.client.get(reverse("moderation_reports"))

        self.assertEqual(len(many), len(few))

    def test_several_reports_close_at_once_with_one_outcome(self):
        one, two = self.a_report(), self.a_report(account=DAN)
        report_close(by=self.handler, report=two, outcome=ReportOutcome.ACTION_TAKEN)
        self.client.force_login(self.handler)

        answer = self.client.post(
            reverse("moderation_reports_close"),
            {"reports": [one.pk, two.pk], "outcome": ReportOutcome.NO_VIOLATION},
        )

        self.assertRedirects(answer, reverse("moderation_reports"))
        one.refresh_from_db()
        two.refresh_from_db()
        self.assertEqual(one.outcome, ReportOutcome.NO_VIOLATION)
        self.assertEqual(two.outcome, ReportOutcome.ACTION_TAKEN)
        closed = ModerationAction.objects.filter(kind=ModerationAction.Kind.REPORT_CLOSED)
        self.assertEqual(closed.count(), 2)

    def test_closing_none_or_without_an_outcome_closes_nothing(self):
        report = self.a_report()
        self.client.force_login(self.handler)

        self.client.post(reverse("moderation_reports_close"), {"reports": [report.pk]})
        self.client.post(reverse("moderation_reports_close"), {"outcome": "no_violation"})

        report.refresh_from_db()
        self.assertTrue(report.is_open)


class ReportPageTests(ReportsTestCase):
    def test_the_page_shows_what_was_reported_and_by_whom(self):
        report = self.a_report(comment="<b>Rude</b>", category=ReportCategory.SPAM)
        self.client.force_login(self.handler)

        page = self.client.get(reverse("moderation_report", args=[report.pk]))

        self.assertContains(page, "from @alice")
        self.assertContains(page, "@carol@peer.example")
        self.assertContains(page, "&lt;b&gt;Rude&lt;/b&gt;")
        self.assertContains(page, "Spam")

    def test_a_post_dated_where_no_database_could_keep_it_is_shown_undated(self):
        self.client.force_login(self.handler)
        for moment in UNKEEPABLE:
            with self.subTest(moment):
                report = self.a_report(posts=[a_peer_post(words="Dated nowhere", published=moment)])

                page = self.client.get(reverse("moderation_report", args=[report.pk]))

                self.assertContains(page, "Dated nowhere")
                self.assertIsNone(report.snapshots.get().published)

    def a_report_keeping(self, address):
        report = self.a_report()
        FediReport.objects.filter(pk=report.pk).update(
            account_copy={"name": "Carol", "avatar": address, "url": address}
        )
        FediReportedPost.objects.create(
            report=report,
            note_id="https://peer.example/notes/1",
            url=address,
            content="<p>Words</p>",
            media=[{"url": address, "type": "Image", "name": "pic"}],
        )
        return report

    def test_a_kept_address_no_browser_opens_as_a_page_is_no_link(self):
        self.client.force_login(self.handler)
        for address in HOSTILE:
            with self.subTest(address=address):
                report = self.a_report_keeping(address)

                page = self.client.get(reverse("moderation_report", args=[report.pk]))

                self.assertContains(page, "Words")
                self.assertNotContains(page, "pic")
                for link in links_in(page):
                    self.assertIn(scheme_a_browser_reads(link), ("", "http", "https"))

    def test_a_kept_address_a_browser_opens_stays_a_link(self):
        self.client.force_login(self.handler)
        report = self.a_report_keeping("https://peer.example/a.png")

        page = self.client.get(reverse("moderation_report", args=[report.pk]))

        self.assertEqual(links_in(page).count("https://peer.example/a.png"), 3)

    def test_closing_asks_how_it_ended_and_keeps_the_note(self):
        report = self.a_report()
        self.client.force_login(self.handler)

        refused = self.client.post(reverse("moderation_report_close", args=[report.pk]), {})
        closed = self.client.post(
            reverse("moderation_report_close", args=[report.pk]),
            {"outcome": ReportOutcome.ACTION_TAKEN, "note": "Warned them."},
        )

        self.assertEqual(refused.status_code, 400)
        self.assertRedirects(closed, reverse("moderation_report", args=[report.pk]))
        report.refresh_from_db()
        self.assertEqual((report.outcome, report.resolved_by), ("action_taken", self.handler))
        self.assertEqual(ReportNote.objects.get().text, "Warned them.")

    def test_closing_one_may_close_the_others_on_the_same_account(self):
        report, other, elsewhere = self.a_report(), self.a_report(), self.a_report(account=DAN)

        closed = report_close(
            by=self.handler,
            report=report,
            outcome=ReportOutcome.NO_VIOLATION,
            with_the_others=True,
        )

        self.assertEqual(closed, 2)
        other.refresh_from_db()
        elsewhere.refresh_from_db()
        self.assertFalse(other.is_open)
        self.assertTrue(elsewhere.is_open)

    def test_a_closed_report_reopens_and_the_log_says_so(self):
        report = self.a_report()
        report_close(by=self.handler, report=report, outcome=ReportOutcome.NO_VIOLATION)

        self.assertTrue(report_reopen(by=self.handler, report=report))
        self.assertFalse(report_reopen(by=self.handler, report=report))

        report.refresh_from_db()
        self.assertEqual((report.outcome, report.resolved_at), ("", None))
        self.client.force_login(self.handler)
        page = self.client.get(reverse("moderation_report", args=[report.pk]))
        self.assertContains(
            page,
            "<strong>@handler</strong> reopened a report on <strong>@carol@peer.example</strong>.",
            html=True,
        )

    def test_a_report_changes_category_while_open_and_keeps_a_cited_rule_as_it_read(self):
        rule = rule_create(by=None, text="Be kind")
        other = rule_create(by=None, text="No spoilers")
        report = self.a_report(
            category=ReportCategory.VIOLATION, rules=[{"id": rule.pk, "text": "Be kind"}]
        )
        rule_update(by=None, rule=rule, text="Be kind to everyone")

        report_recategorise(
            by=self.handler, report=report, category=ReportCategory.VIOLATION, rules=[rule, other]
        )

        report.refresh_from_db()
        self.assertEqual([r["text"] for r in report.rules], ["Be kind", "No spoilers"])
        line = ModerationAction.objects.get(kind=ModerationAction.Kind.REPORT_CHANGED)
        self.assertEqual(line.data, {"rules": [[rule.pk], [rule.pk, other.pk]]})

    def test_a_closed_report_keeps_its_category(self):
        report = self.a_report()
        report_close(by=self.handler, report=report, outcome=ReportOutcome.NO_VIOLATION)

        self.assertFalse(
            report_recategorise(by=self.handler, report=report, category=ReportCategory.SPAM)
        )

    def test_a_note_is_added_for_the_other_moderators(self):
        report = self.a_report()
        self.client.force_login(self.handler)

        self.client.post(reverse("moderation_report_note", args=[report.pk]), {"text": "Looking."})

        self.assertContains(
            self.client.get(reverse("moderation_report", args=[report.pk])), "Looking."
        )

    def test_a_report_on_a_remote_account_is_sent_on_once_by_a_moderator(self):
        report = self.a_report()

        with (
            patch("fedi.tasks.send_to_actor.apply_async") as sending,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(report_forward(by=self.handler, report=report))
            self.assertFalse(report_forward(by=self.handler, report=report))

        self.assertEqual(sending.call_count, 1)
        report.refresh_from_db()
        self.assertEqual(report.forward, ForwardState.PENDING)
        self.assertTrue(
            ModerationAction.objects.filter(kind=ModerationAction.Kind.REPORT_FORWARDED).exists()
        )

    def test_a_report_on_one_of_ours_has_nowhere_to_be_sent(self):
        bob = a_member("bob")
        report = self.a_report(account=f"https://example.com/users/{bob.username}")

        self.assertFalse(report_forward(by=self.handler, report=report))

    def test_somebody_who_does_not_handle_reports_can_do_nothing_with_them(self):
        report = self.a_report()
        reader = staff("reader", a_role("Readers", 5, Capability.VIEW_AUDIT_LOG))
        self.client.force_login(reader)

        for name in (
            "moderation_report_close",
            "moderation_report_note",
            "moderation_report_forward",
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    self.client.post(reverse(name, args=[report.pk]), {}).status_code, 403
                )
        with self.assertRaises(PermissionDenied):
            reports_close(by=reader, reports=[report], outcome=ReportOutcome.NO_VIOLATION)

    def test_the_page_reopens_a_report_and_says_so(self):
        report = self.a_report()
        report_close(by=self.handler, report=report, outcome=ReportOutcome.NO_VIOLATION)
        self.client.force_login(self.handler)

        answer = self.client.post(
            reverse("moderation_report_reopen", args=[report.pk]), follow=True
        )

        self.assertContains(answer, "Report reopened.")
        report.refresh_from_db()
        self.assertTrue(report.is_open)

    def test_the_page_changes_the_category_or_says_why_not(self):
        report = self.a_report()
        self.client.force_login(self.handler)
        url = reverse("moderation_report_category", args=[report.pk])

        refused = self.client.post(url, {"category": "nonsense"})
        saved = self.client.post(url, {"category": ReportCategory.SPAM}, follow=True)
        report_close(by=self.handler, report=report, outcome=ReportOutcome.NO_VIOLATION)
        closed = self.client.post(url, {"category": ReportCategory.OTHER}, follow=True)

        self.assertEqual(refused.status_code, 400)
        self.assertContains(refused, '<details class="mt-2" open>', status_code=400)
        self.assertContains(saved, "Category saved.")
        self.assertContains(closed, "Reopen it first.")
        report.refresh_from_db()
        self.assertEqual(report.category, ReportCategory.SPAM)

    def test_the_page_sends_a_report_on_once(self):
        report = self.a_report()
        self.client.force_login(self.handler)
        url = reverse("moderation_report_forward", args=[report.pk])

        with (
            patch("fedi.tasks.send_to_actor.apply_async") as sending,
            self.captureOnCommitCallbacks(execute=True),
        ):
            first = self.client.post(url, follow=True)
            second = self.client.post(url, follow=True)

        self.assertContains(first, "on its way to that server")
        self.assertContains(second, "already sent on")
        self.assertEqual(sending.call_count, 1)

    def test_a_closed_report_by_a_moderator_since_gone_names_nobody(self):
        report = self.a_report()
        gone = staff("gone", a_role("Gone", 9, Capability.MANAGE_REPORTS))
        report_close(by=gone, report=report, outcome=ReportOutcome.NO_VIOLATION)
        gone.delete()
        self.client.force_login(self.handler)

        page = self.client.get(reverse("moderation_report", args=[report.pk]))

        self.assertContains(page, " by somebody.")
        self.assertNotContains(page, "@somebody")

    def test_posts_named_with_no_copy_are_still_listed(self):
        report = FediReport.objects.create(
            account=CAROL,
            ap_id="https://example.com/actor/flags/old",
            posts=["https://peer.example/notes/1"],
        )
        self.client.force_login(self.handler)

        page = self.client.get(reverse("moderation_report", args=[report.pk]))

        self.assertContains(page, "https://peer.example/notes/1")
        self.assertNotContains(page, "names the account, no post of it")

    def test_a_retired_rule_stays_cited_when_the_category_is_changed_again(self):
        rule = rule_create(by=None, text="Be kind")
        report = self.a_report(
            category=ReportCategory.VIOLATION, rules=[{"id": rule.pk, "text": "Be kind"}]
        )
        rule_retire(by=None, rule=rule)
        self.client.force_login(self.handler)

        page = self.client.get(reverse("moderation_report", args=[report.pk]))
        self.client.post(
            reverse("moderation_report_category", args=[report.pk]),
            {"category": ReportCategory.VIOLATION},
        )

        self.assertContains(
            page, 'value="violation" class="form-select" id="id_category" selected', count=0
        )
        report.refresh_from_db()
        self.assertEqual(report.rules, [{"id": rule.pk, "text": "Be kind"}])
        self.assertEqual(report.category, ReportCategory.VIOLATION)

    def test_closing_several_returns_to_the_queue_as_it_was_narrowed(self):
        report = self.a_report()
        self.client.force_login(self.handler)
        narrowed = reverse("moderation_reports") + "?category=other"

        answer = self.client.post(
            reverse("moderation_reports_close"),
            {"reports": [report.pk], "outcome": "no_violation", "back": narrowed},
        )
        elsewhere = self.client.post(
            reverse("moderation_reports_close"),
            {"reports": [report.pk], "outcome": "no_violation", "back": "https://evil.example/"},
        )

        self.assertRedirects(answer, narrowed, fetch_redirect_response=False)
        self.assertRedirects(
            elsewhere, reverse("moderation_reports"), fetch_redirect_response=False
        )

    def test_a_staff_forward_says_the_words_stay_here(self):
        report = self.a_report(comment="Private words")
        self.client.force_login(self.handler)

        page = self.client.get(reverse("moderation_report", args=[report.pk]))

        self.assertContains(page, "The words stay here")

    def test_a_report_from_another_server_says_which(self):
        report = FediReport.objects.create(
            origin=ReportOrigin.SERVER,
            sent_by="https://peer.example/actor",
            account=CAROL,
            ap_id="https://peer.example/flags/1",
        )
        self.client.force_login(self.handler)

        page = self.client.get(reverse("moderation_report", args=[report.pk]))

        self.assertContains(page, "from peer.example")


class ReportOfAPostPastAnyDatabaseTests(ReportsTestCase):
    def test_its_page_opens_and_it_can_be_closed_from_there(self):
        report = self.a_report(posts=[a_peer_post(words="Late", published=PAST_ANY_DATABASE)])
        self.client.force_login(self.handler)

        page = self.client.get(reverse("moderation_report", args=[report.pk]))
        closed = self.client.post(
            reverse("moderation_report_close", args=[report.pk]),
            {"outcome": ReportOutcome.NO_VIOLATION},
        )

        self.assertContains(page, "Late")
        self.assertEqual(closed.status_code, 302)
        report.refresh_from_db()
        self.assertEqual(report.outcome, ReportOutcome.NO_VIOLATION)
