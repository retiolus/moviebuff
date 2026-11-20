"""Members of this server, for whoever moderates them: lists, pages, what is decided and told."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice

from fedi.models import FediActor, ReportCategory
from fedi.services.reports import file_report
from moderation.models import (
    AccountDecision,
    AccountNote,
    Capability,
    DecisionKind,
    ModerationAction,
    ServerRule,
)
from moderation.services.local_accounts import member_decide
from movies.models import Movie, Watched, Watchlist
from notifications.tests.harness import a_member as a_federated_member
from users.models import SUSPENSION_GRACE, Restriction

from .harness import a_member, a_role, a_superuser, staff

ALL_OF_IT = (
    Capability.MANAGE_USERS,
    Capability.DELETE_USER_DATA,
    Capability.MANAGE_REPORTS,
    Capability.VIEW_AUDIT_LOG,
)
Kind = ModerationAction.Kind


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class LocalAccountsTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.rule = ServerRule.objects.create(position=1, text="Be kind")
        self.other_rule = ServerRule.objects.create(position=2, text="No spoilers")
        self.mod = staff("mod", a_role("Moderators", 10, *ALL_OF_IT))
        self.alice = a_federated_member("alice")
        self.client.force_login(self.mod)

    def page(self, member=None):
        return reverse("moderation_local_account", args=[(member or self.alice).username])

    def decide_url(self, kind, member=None):
        return reverse("moderation_local_decide", args=[(member or self.alice).username, kind])

    def decide(self, kind, member=None, **fields):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.decide_url(kind, member), fields)

    def restriction(self, member=None):
        member = member or self.alice
        member.userprofile.refresh_from_db()
        return member.userprofile.restriction

    def log(self, kind):
        return ModerationAction.objects.filter(kind=kind)


class AccessTests(LocalAccountsTestCase):
    def local_pages(self):
        return [
            reverse("moderation_accounts") + "?scope=local",
            self.page(),
            self.decide_url("warn"),
        ]

    def test_a_stranger_is_answered_404(self):
        self.client.force_login(a_member("bob"))
        for url in self.local_pages():
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(self.page()).status_code, 404)

    def test_staff_holding_only_the_federation_capability_are_refused_the_local_pages(self):
        self.client.force_login(staff("fed", a_role("Fed", 5, Capability.MANAGE_FEDERATION)))
        for url in self.local_pages():
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)

    def test_staff_holding_only_manage_users_are_refused_the_remote_pages(self):
        self.client.force_login(staff("users", a_role("Users", 5, Capability.MANAGE_USERS)))
        for url in (
            reverse("moderation_accounts") + "?scope=remote",
            reverse("moderation_remote_account") + "?id=https://bad.example/users/carol",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)

    def test_a_username_nobody_has_is_answered_404(self):
        self.assertEqual(
            self.client.get(reverse("moderation_local_account", args=["nobody"])).status_code, 404
        )

    def test_the_switch_is_drawn_for_staff_who_may_open_both_lists(self):
        both = staff(
            "both", a_role("Both", 6, Capability.MANAGE_USERS, Capability.MANAGE_FEDERATION)
        )
        self.client.force_login(both)

        switch = self.client.get(reverse("moderation_accounts"))

        self.assertContains(switch, "?scope=local")
        self.assertContains(switch, "?scope=remote")

    def test_staff_holding_only_manage_users_land_on_the_local_list_without_a_switch(self):
        self.client.force_login(staff("users", a_role("Users", 5, Capability.MANAGE_USERS)))

        listing = self.client.get(reverse("moderation_accounts"))

        self.assertContains(listing, "@alice")
        self.assertNotContains(listing, "?scope=remote")


class ListTests(LocalAccountsTestCase):
    def test_the_list_narrows_by_state_and_by_name(self):
        bob = a_member("bob")
        member_decide(by=self.mod, user=bob, kind=DecisionKind.FREEZE)
        member_decide(by=self.mod, user=self.alice, kind=DecisionKind.LIMIT)
        url = reverse("moderation_accounts")

        frozen = self.client.get(url, {"scope": "local", "state": "frozen"})
        named = self.client.get(url, {"scope": "local", "q": "ali"})

        self.assertContains(frozen, "@bob")
        self.assertNotContains(frozen, "@alice")
        self.assertContains(named, "@alice")
        self.assertNotContains(named, "@bob")


class SortTests(LocalAccountsTestCase):
    def setUp(self):
        super().setUp()
        now = timezone.now()
        self.bob, self.zoe = a_member("bob"), a_member("Zoe")
        dates = {
            self.mod: (30, None),
            self.alice: (20, 1),
            self.bob: (10, 5),
            self.zoe: (1, None),
        }
        for member, (joined, seen) in dates.items():
            get_user_model().objects.filter(pk=member.pk).update(
                date_joined=now - timedelta(days=joined),
                last_login=None if seen is None else now - timedelta(days=seen),
            )
        film = Movie.objects.create(tmdb_id=1, title="Dune", overview="")
        Watched.objects.create(user=self.bob, movie=film, watched_date=now)
        Watched.objects.create(user=self.bob, movie=film, watched_date=now)
        Watchlist.objects.create(user=self.alice, movie=film)

    def names(self, **asked):
        page = self.client.get(reverse("moderation_accounts"), {"scope": "local", **asked})
        return [member.username for member in page.context["rows"]]

    def test_members_come_newest_first_and_sort_by_name_sign_in_or_entries(self):
        self.assertEqual(self.names(), ["Zoe", "bob", "alice", "mod"])
        self.assertEqual(self.names(sort="name"), ["alice", "bob", "mod", "Zoe"])
        self.assertEqual(self.names(sort="seen"), ["alice", "bob", "Zoe", "mod"])
        self.assertEqual(self.names(sort="entries"), ["bob", "alice", "Zoe", "mod"])

    def test_the_figure_sorted_on_is_shown_on_each_line(self):
        url = reverse("moderation_accounts")

        self.assertContains(
            self.client.get(url, {"scope": "local", "sort": "entries"}), "2 entries"
        )
        self.assertContains(
            self.client.get(url, {"scope": "local", "sort": "seen"}), "never signed in"
        )

    def test_the_list_narrows_to_a_role_or_to_the_owners(self):
        root = a_superuser()
        helpers = a_role("Helpers", 5, Capability.MANAGE_USERS)
        staff("hal", helpers)

        self.assertEqual(self.names(role=str(helpers.pk)), ["hal"])
        self.assertEqual(self.names(role="owner"), [root.username])

    def test_an_unknown_sort_or_role_reads_as_the_default(self):
        for asked in (
            {"sort": "nonsense"},
            {"role": "nonsense"},
            {"role": "99999999999999999999"},
            {"role": "²"},
        ):
            with self.subTest(asked=asked):
                self.assertEqual(self.names(**asked), ["Zoe", "bob", "alice", "mod"])

    def test_the_next_page_keeps_the_sort_and_the_role(self):
        helpers = a_role("Helpers", 5, Capability.MANAGE_USERS)
        for n in range(51):
            staff(f"extra{n:02d}", helpers)
        asked = {"scope": "local", "sort": "name", "role": str(helpers.pk)}

        page = self.client.get(reverse("moderation_accounts"), asked)
        rest = self.client.get(page.context["next_page_url"])

        self.assertIn("sort=name", page.context["next_page_url"])
        self.assertIn(f"role={helpers.pk}", page.context["next_page_url"])
        self.assertEqual([member.username for member in rest.context["rows"]], ["extra50"])

    def test_sorting_by_entries_costs_the_same_however_many_members(self):
        url = reverse("moderation_accounts")
        asked = {"scope": "local", "sort": "entries"}
        self.client.get(url, asked)
        with CaptureQueriesContext(connection) as few:
            self.client.get(url, asked)
        for n in range(8):
            a_member(f"more{n}")
        with CaptureQueriesContext(connection) as many:
            self.client.get(url, asked)

        self.assertEqual(len(many), len(few))


class DecisionTests(LocalAccountsTestCase):
    def test_each_decision_is_recorded_logged_and_sets_what_it_says(self):
        expected = {
            "warn": ("", Kind.ACCOUNT_WARNED),
            "limit": (Restriction.LIMITED, Kind.ACCOUNT_LIMITED),
            "freeze": (Restriction.FROZEN, Kind.ACCOUNT_FROZEN),
            "suspend": (Restriction.SUSPENDED, Kind.ACCOUNT_SUSPENDED),
        }
        for kind, (state, log_kind) in expected.items():
            with self.subTest(kind=kind):
                member = a_member(f"member-{kind}")

                done = self.decide(kind, member, reason="Because.", rules=[self.rule.pk])

                self.assertRedirects(done, self.page(member))
                self.assertEqual(self.restriction(member), state)
                decision = AccountDecision.objects.get(member=member)
                self.assertEqual(decision.kind, kind)
                self.assertEqual(decision.reason, "Because.")
                self.assertEqual(decision.by, self.mod)
                line = self.log(log_kind).get(target_ref=f"user:{member.pk}")
                self.assertEqual(line.target_label, member.username)
                self.assertEqual(line.data["decision"], decision.pk)

    def test_the_rules_cited_are_kept_as_they_read_then(self):
        self.decide("warn", rules=[self.rule.pk, self.other_rule.pk])
        self.rule.text = "Be excellent"
        self.rule.save()

        decision = AccountDecision.objects.get()

        self.assertEqual(
            decision.rules,
            [
                {"id": self.rule.pk, "text": "Be kind"},
                {"id": self.other_rule.pk, "text": "No spoilers"},
            ],
        )

    def test_a_rule_that_is_not_the_servers_is_refused(self):
        retired = ServerRule.objects.create(position=3, text="Old", retired_at=timezone.now())

        refused = self.decide("warn", rules=[retired.pk])

        self.assertEqual(refused.status_code, 400)
        self.assertFalse(AccountDecision.objects.exists())

    def test_a_limit_or_a_freeze_may_end_on_a_day_and_not_before_tomorrow(self):
        later = (timezone.localdate() + timedelta(days=3)).isoformat()

        self.decide("freeze", until=later)
        too_soon = self.decide("limit", until=timezone.localdate().isoformat())

        self.assertEqual(too_soon.status_code, 400)
        decision = AccountDecision.objects.get()
        self.assertEqual(timezone.localtime(decision.ends_at).date().isoformat(), later)
        self.alice.userprofile.refresh_from_db()
        self.assertEqual(self.alice.userprofile.restriction_ends_at, decision.ends_at)

    def test_a_suspension_names_the_day_the_account_is_erased(self):
        self.decide("suspend")

        decision = AccountDecision.objects.get()

        self.assertAlmostEqual(
            decision.ends_at, timezone.now() + SUSPENSION_GRACE, delta=timedelta(minutes=1)
        )
        self.alice.userprofile.refresh_from_db()
        self.assertEqual(self.alice.userprofile.restriction_ends_at, decision.ends_at)

    def test_suspending_again_or_lifting_nothing_changes_nothing(self):
        self.decide("suspend")
        again = self.decide("suspend")
        member = a_member("free")

        self.assertRedirects(again, self.page())
        self.assertEqual(AccountDecision.objects.filter(member=self.alice).count(), 1)
        self.assertEqual(self.client.get(self.decide_url("lift", member)).status_code, 404)

    def test_lifting_ends_the_restriction_and_tells_the_member(self):
        self.decide("freeze")

        self.decide("lift", reason="Sorted.")

        self.assertEqual(self.restriction(), "")
        lifted = AccountDecision.objects.get(kind=DecisionKind.LIFT)
        self.assertEqual(lifted.reason, "Sorted.")
        self.assertEqual(lifted.rules, [])
        self.assertTrue(self.log(Kind.ACCOUNT_UNBLOCKED).filter(target_label="alice").exists())

    def test_an_unknown_decision_is_answered_404(self):
        self.assertEqual(self.client.get(self.decide_url("ban")).status_code, 404)

    def test_the_form_offers_the_rules_and_an_end_only_where_they_mean_something(self):
        limit = self.client.get(self.decide_url("limit"))
        lift = self.client.get(self.decide_url("lift"))
        self.decide("limit")
        lift = self.client.get(self.decide_url("lift"))

        self.assertContains(limit, "Be kind")
        self.assertContains(limit, 'name="until"')
        self.assertNotContains(lift, "Be kind")
        self.assertNotContains(lift, 'name="until"')


@override_settings(EMAIL_HOST="smtp.example.com")
class MailTests(LocalAccountsTestCase):
    def sent(self):
        return patch("moviebuff.tasks.send_mail.apply_async")

    def test_a_decision_is_mailed_to_the_member_with_what_the_moderators_wrote(self):
        self.alice.email = "alice@example.org"
        self.alice.save()

        with self.sent() as queued:
            self.decide("limit", reason="Stop that.", rules=[self.rule.pk])

        args = queued.call_args.kwargs["args"]
        to, subject, body, purpose = args
        self.assertEqual(to, "alice@example.org")
        self.assertIn("limited", subject)
        self.assertIn("Stop that.", body)
        self.assertIn("Be kind", body)
        self.assertIn(reverse("account_standing"), body)
        self.assertEqual(purpose, "decision.limit")

    def test_a_suspension_mail_gives_the_erasure_day(self):
        self.alice.email = "alice@example.org"
        self.alice.save()

        with self.sent() as queued:
            self.decide("suspend")

        body = queued.call_args.kwargs["args"][2]
        self.assertIn("erased on", body)

    def test_nothing_is_mailed_to_a_member_with_no_address(self):
        with self.sent() as queued:
            self.decide("warn")

        queued.assert_not_called()
        self.assertTrue(AccountDecision.objects.exists())

    @override_settings(EMAIL_HOST="")
    def test_a_server_that_sends_no_mail_still_records_the_decision(self):
        self.alice.email = "alice@example.org"
        self.alice.save()

        with self.sent() as queued:
            self.decide("warn")

        queued.assert_not_called()
        self.assertEqual(AccountDecision.objects.get().mailed_at, None)

    def test_the_decision_remembers_when_the_mail_server_took_the_letter(self):
        from moderation.services.local_accounts import mark_decision_mailed

        self.decide("warn")
        decision = AccountDecision.objects.get()

        mark_decision_mailed(decision.pk, sent=False)
        decision.refresh_from_db()
        self.assertIsNone(decision.mailed_at)
        mark_decision_mailed(decision.pk, sent=True)
        decision.refresh_from_db()
        self.assertIsNotNone(decision.mailed_at)


class WhoMayBeActedOnTests(LocalAccountsTestCase):
    def assert_refused(self, target):
        for kind in ("warn", "suspend"):
            with self.subTest(kind=kind):
                self.assertEqual(self.client.get(self.decide_url(kind, target)).status_code, 403)
                self.assertEqual(self.decide(kind, target).status_code, 403)
        self.assertFalse(AccountDecision.objects.exists())
        self.assertNotContains(self.client.get(self.page(target)), self.decide_url("warn", target))

    def test_staff_cannot_act_on_themselves(self):
        self.assert_refused(self.mod)

    def test_nor_on_a_superuser(self):
        self.assert_refused(a_superuser("root"))

    def test_nor_on_somebody_holding_a_role_at_or_above_their_own(self):
        equal = staff("equal", a_role("Equals", 10, Capability.VIEW_AUDIT_LOG))
        above = staff("above", a_role("Above", 20, Capability.VIEW_AUDIT_LOG))
        self.assert_refused(equal)
        self.assert_refused(above)

    def test_somebody_holding_a_lower_role_may_be_acted_on(self):
        below = staff("below", a_role("Below", 5, Capability.VIEW_AUDIT_LOG))

        self.assertRedirects(self.decide("warn", below), self.page(below))

    def test_a_superuser_may_act_on_staff(self):
        self.client.force_login(a_superuser("root"))

        self.assertRedirects(self.decide("warn", self.mod), self.page(self.mod))


class TwoStepTests(LocalAccountsTestCase):
    def turn_off(self):
        return self.client.post(
            reverse("moderation_local_two_factor_off", args=[self.alice.username])
        )

    def test_the_button_is_drawn_only_for_a_member_who_has_it_on(self):
        self.assertNotContains(self.client.get(self.page()), "two-factor/off")
        TOTPDevice.objects.create(user=self.alice, name="phone", confirmed=True)

        self.assertContains(self.client.get(self.page()), "two-factor/off")

    def test_it_turns_it_off_and_logs_it(self):
        TOTPDevice.objects.create(user=self.alice, name="phone", confirmed=True)

        self.assertRedirects(self.turn_off(), self.page())

        self.assertFalse(TOTPDevice.objects.filter(user=self.alice).exists())
        self.assertTrue(self.log(Kind.TWO_FACTOR_OFF).filter(target_label="alice").exists())

    def test_it_is_refused_for_a_member_out_of_reach(self):
        self.client.force_login(staff("lowly", a_role("Lowly", 2, Capability.MANAGE_USERS)))
        TOTPDevice.objects.create(user=self.mod, name="phone", confirmed=True)

        refused = self.client.post(
            reverse("moderation_local_two_factor_off", args=[self.mod.username])
        )

        self.assertEqual(refused.status_code, 403)


class ReplacingALimitTests(LocalAccountsTestCase):
    def test_freezing_or_suspending_a_limited_member_says_it_replaces_the_limit(self):
        self.decide("limit")

        for kind in ("freeze", "suspend"):
            with self.subTest(kind=kind):
                self.assertContains(
                    self.client.get(self.decide_url(kind)),
                    "This replaces the limit: lifting it later lifts everything.",
                )

    def test_nothing_is_said_when_the_member_is_not_limited(self):
        for kind in ("freeze", "suspend", "limit"):
            with self.subTest(kind=kind):
                self.assertNotContains(self.client.get(self.decide_url(kind)), "replaces the limit")
        self.decide("freeze")
        self.assertNotContains(self.client.get(self.decide_url("suspend")), "replaces the limit")


class EraseTests(LocalAccountsTestCase):
    def erase_url(self, member=None):
        return reverse("moderation_local_erase", args=[(member or self.alice).username])

    def test_only_a_suspended_account_can_be_erased(self):
        self.assertEqual(self.client.get(self.erase_url()).status_code, 404)
        self.assertEqual(self.client.post(self.erase_url()).status_code, 404)
        self.assertTrue(get_user_model().objects.filter(username="alice").exists())
        self.assertNotContains(self.client.get(self.page()), self.erase_url())

    def test_it_asks_first_then_erases_and_keeps_the_log_and_the_decision(self):
        self.decide("suspend", reason="Gone.")
        pk = self.alice.pk

        self.assertContains(self.client.get(self.page()), self.erase_url())
        confirm = self.client.get(self.erase_url())
        self.assertContains(confirm, "cannot be undone")
        self.assertTrue(get_user_model().objects.filter(pk=pk).exists())
        done = self.client.post(self.erase_url())

        self.assertRedirects(done, reverse("moderation_accounts") + "?scope=local")
        self.assertFalse(get_user_model().objects.filter(pk=pk).exists())
        line = self.log(Kind.ACCOUNT_ERASED).get()
        self.assertEqual((line.target_label, line.target_ref), ("alice", f"user:{pk}"))
        decision = AccountDecision.objects.get()
        self.assertEqual((decision.username, decision.member), ("alice", None))

    def test_a_suspension_lifted_just_before_is_not_erased_over(self):
        from moderation.services.local_accounts import EraseRefused, member_erase

        self.decide("suspend")
        self.decide("lift")

        with patch(
            "moderation.services.local_accounts.restriction_of", return_value=Restriction.SUSPENDED
        ):
            with self.assertRaises(EraseRefused):
                member_erase(by=self.mod, user=self.alice)

        self.assertTrue(get_user_model().objects.filter(pk=self.alice.pk).exists())
        self.assertFalse(self.log(Kind.ACCOUNT_ERASED).exists())

    def test_it_takes_the_erase_capability_and_not_only_manage_users(self):
        self.decide("suspend")
        self.client.force_login(staff("users", a_role("Users", 5, Capability.MANAGE_USERS)))

        self.assertEqual(self.client.post(self.erase_url()).status_code, 403)
        self.assertTrue(get_user_model().objects.filter(username="alice").exists())

    def test_it_is_refused_for_a_member_out_of_reach(self):
        self.assertEqual(self.client.get(self.erase_url(a_superuser("root"))).status_code, 403)


class NoteTests(LocalAccountsTestCase):
    def test_a_note_is_kept_for_the_other_moderators(self):
        done = self.client.post(
            reverse("moderation_local_note", args=["alice"]), {"text": "Watch this one."}
        )

        self.assertRedirects(done, self.page() + "#notes", fetch_redirect_response=False)
        note = AccountNote.objects.get()
        self.assertEqual((note.actor_id, note.by_label), (self.alice.fediactor.actor_id, "mod"))
        self.assertContains(self.client.get(self.page()), "Watch this one.")


class NoteWithoutAnActorTests(LocalAccountsTestCase):
    def test_a_member_with_no_actor_row_can_be_noted_by_the_address_they_would_have(self):
        bob = a_member("bob")
        FediActor.objects.filter(user=bob).delete()
        bob = get_user_model().objects.get(pk=bob.pk)
        self.assertFalse(hasattr(bob, "fediactor"))
        url = reverse("moderation_local_note", args=["bob"])

        page = self.client.get(self.page(bob))
        done = self.client.post(url, {"text": "Watch this one."})

        self.assertRedirects(done, self.page(bob) + "#notes", fetch_redirect_response=False)
        self.assertContains(page, url)
        self.assertEqual(AccountNote.objects.get().actor_id, "https://example.com/users/bob")
        self.assertContains(self.client.get(self.page(bob)), "Watch this one.")


class PageTests(LocalAccountsTestCase):
    def test_the_page_shows_the_state_the_decisions_and_what_was_done(self):
        self.decide("freeze", reason="Cool off.")

        page = self.client.get(self.page())

        self.assertContains(page, "Frozen")
        self.assertContains(page, "Cool off.")
        self.assertContains(page, "froze")

    def test_it_lists_the_reports_about_the_member(self):
        reporter = a_federated_member("bob")
        report = file_report(
            reporter=reporter, account=self.alice.fediactor.actor_id, category=ReportCategory.SPAM
        )

        page = self.client.get(self.page())

        self.assertContains(page, reverse("moderation_report", args=[report.pk]))
