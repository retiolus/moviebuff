"""What a member reads of their own standing: the page, and the banner on every other page."""

from datetime import timedelta

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from moderation.models import AccountDecision, DecisionKind
from moderation.services.local_accounts import entry_remove, member_decide
from movies.models import Movie, Watched
from users.services_restrictions import leave

from .harness import a_member
from .test_accounts_local import LocalAccountsTestCase


@override_settings(LANGUAGE_CODE="en")
class StandingTests(LocalAccountsTestCase):
    def setUp(self):
        super().setUp()
        self.client.logout()
        self.client.force_login(self.alice)
        self.standing = reverse("account_standing")
        self.elsewhere = reverse("settings")

    def decide_about_alice(self, kind=DecisionKind.WARN, **fields):
        return member_decide(by=self.mod, user=self.alice, kind=kind, **fields)

    def test_the_page_asks_for_a_signed_in_member(self):
        self.client.logout()

        self.assertEqual(self.client.get(self.standing).status_code, 302)

    def test_a_member_in_good_standing_is_told_nothing_restricts_them(self):
        page = self.client.get(self.standing)

        self.assertContains(page, "Nothing restricts your account.")
        self.assertContains(page, "Nothing yet.")
        self.assertNotContains(self.client.get(self.elsewhere), self.standing)

    def test_it_lists_the_decisions_newest_first_with_their_reasons_and_rules(self):
        self.decide_about_alice(DecisionKind.WARN, reason="First words.", rules=[self.rule])
        self.decide_about_alice(DecisionKind.LIMIT, reason="Second words.")

        page = self.client.get(self.standing)

        content = page.content.decode()
        self.assertLess(content.index("Second words."), content.index("First words."))
        self.assertContains(page, "Be kind")
        self.assertContains(page, "Limited")
        self.assertContains(page, "What you post stays off the feeds")

    def test_it_says_what_a_removal_took_away_and_names_nobody(self):
        film = Movie.objects.create(tmdb_id=1, title="Dune", overview="")
        entry = Watched.objects.create(
            user=self.alice, movie=film, watched_date=timezone.now(), review="The ending."
        )
        entry_remove(by=self.mod, user=self.alice, kind="film", entry=entry, reason="Spoilers.")

        page = self.client.get(self.standing)

        self.assertContains(page, "Movie viewing")
        self.assertContains(page, "Dune")
        self.assertContains(page, "Spoilers.")
        self.assertNotContains(page, "@mod")

    def test_a_limit_or_a_freeze_says_until_when(self):
        self.decide_about_alice(DecisionKind.FREEZE, ends_at=timezone.now() + timedelta(days=3))

        self.assertContains(self.client.get(self.standing), "This lasts until")

    def test_a_suspended_member_reads_the_day_the_account_is_erased(self):
        self.decide_about_alice(DecisionKind.SUSPEND)

        page = self.client.get(self.standing)

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Your account will be erased on")

    def test_a_banner_on_every_page_links_to_a_decision_not_read_until_the_page_is_opened(self):
        self.decide_about_alice(DecisionKind.WARN)

        before = self.client.get(self.elsewhere)
        opened = self.client.get(self.standing)
        after = self.client.get(self.elsewhere)

        self.assertContains(before, "The moderators have a message for you.")
        self.assertContains(before, self.standing)
        self.assertContains(opened, "New")
        self.assertNotContains(opened, "The moderators have a message for you.")
        self.assertNotContains(after, "The moderators have a message for you.")
        self.assertIsNotNone(AccountDecision.objects.get().seen_at)

    def test_the_banner_of_a_restriction_stays_while_it_holds(self):
        self.decide_about_alice(DecisionKind.LIMIT)
        self.client.get(self.standing)

        banner = self.client.get(self.elsewhere)

        self.assertContains(banner, "Your account is limited.")

    def test_the_banner_goes_when_the_restriction_is_lifted_and_read(self):
        self.decide_about_alice(DecisionKind.FREEZE)
        self.decide_about_alice(DecisionKind.LIFT)
        self.client.get(self.standing)

        self.assertNotContains(self.client.get(self.elsewhere), self.standing)

    def test_the_banner_is_not_drawn_for_a_stranger_or_on_the_page_it_points_to(self):
        self.decide_about_alice(DecisionKind.LIMIT)
        self.client.logout()
        self.client.force_login(a_member("bob"))

        self.assertNotContains(self.client.get(self.elsewhere), self.standing)
        self.client.force_login(self.alice)
        self.assertNotContains(self.client.get(self.standing), "Read what was decided")

    def test_a_member_leaving_is_reminded_of_the_day_and_the_moderators_are_not_named(self):
        leave(self.alice)
        elsewhere = reverse("data_export")

        page = self.client.get(elsewhere)

        self.assertContains(page, "Your account is being deleted on")
        self.assertContains(page, reverse("account_leaving"))
        self.assertNotContains(page, "The moderators have a message for you.")
        self.decide_about_alice(DecisionKind.WARN)
        self.assertContains(self.client.get(elsewhere), "The moderators have a message for you.")
