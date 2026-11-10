"""What ends on its own for a member: a limit or freeze that runs out, a suspension that erases."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone, translation
from django.utils.translation import gettext

from fedi.models import FediActor
from moderation.models import AccountDecision, DecisionKind, ModerationAction
from moderation.services.local_endings import erase_due_suspensions, lift_due_restrictions
from moderation.tasks import end_due_restrictions, erase_suspended_accounts
from users.models import Restriction, get_or_create_profile
from users.services import erase_account as real
from users.services_restrictions import restrict

from .harness import a_member

Kind = ModerationAction.Kind


class EndingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.now = timezone.now()
        cls.users = {
            name: a_member(name)
            for name in ("limited", "frozen", "ongoing", "suspended", "waiting")
        }
        past, future = cls.now - timedelta(hours=1), cls.now + timedelta(days=3)
        restrict(cls.users["limited"], restriction=Restriction.LIMITED, ends_at=past)
        restrict(cls.users["frozen"], restriction=Restriction.FROZEN, ends_at=past)
        restrict(cls.users["ongoing"], restriction=Restriction.FROZEN, ends_at=future)
        restrict(cls.users["suspended"], restriction=Restriction.SUSPENDED, ends_at=past)
        restrict(cls.users["waiting"], restriction=Restriction.SUSPENDED, ends_at=future)

    def restriction_of(self, name):
        return get_user_model().objects.get(username=name).userprofile.restriction

    def test_limits_and_freezes_that_ran_out_are_lifted_and_nothing_else(self):
        self.assertEqual(lift_due_restrictions(now=self.now), 2)

        self.assertEqual(self.restriction_of("limited"), "")
        self.assertEqual(self.restriction_of("frozen"), "")
        self.assertEqual(self.restriction_of("ongoing"), Restriction.FROZEN)
        self.assertEqual(self.restriction_of("suspended"), Restriction.SUSPENDED)

    def test_the_task_does_the_same(self):
        self.assertEqual(end_due_restrictions(), 2)

    def test_each_lift_is_a_decision_and_a_line_naming_nobody(self):
        lift_due_restrictions(now=self.now)

        decision = AccountDecision.objects.get(username="frozen")
        self.assertEqual(
            (decision.kind, decision.by, decision.by_label), (DecisionKind.LIFT, None, "")
        )
        self.assertEqual(decision.reason, "The end date set by the moderators came.")
        line = ModerationAction.objects.get(kind=Kind.ACCOUNT_UNBLOCKED, target_label="frozen")
        self.assertEqual((line.by, line.by_label), (None, ""))
        self.assertEqual(line.data["decision"], decision.pk)
        self.assertEqual(AccountDecision.objects.count(), 2)

    def test_the_reason_is_written_in_the_members_language(self):
        profile = get_or_create_profile(self.users["frozen"])
        profile.language = "fr"
        profile.save(update_fields=["language"])

        lift_due_restrictions(now=self.now)

        with translation.override("fr"):
            expected = gettext("The end date set by the moderators came.")
        self.assertEqual(AccountDecision.objects.get(username="frozen").reason, expected)

    def test_a_suspension_committed_while_the_sweep_runs_is_not_lifted(self):
        stale = [(self.users["frozen"].pk, Restriction.FROZEN)]
        restrict(self.users["frozen"], restriction=Restriction.SUSPENDED, ends_at=self.now)

        with patch("moderation.services.local_endings.due_lifts", return_value=stale):
            self.assertEqual(lift_due_restrictions(now=self.now), 0)

        self.assertEqual(self.restriction_of("frozen"), Restriction.SUSPENDED)
        self.assertFalse(AccountDecision.objects.filter(username="frozen").exists())

    def test_a_freeze_renewed_while_the_sweep_runs_is_not_lifted(self):
        stale = [(self.users["frozen"].pk, Restriction.FROZEN)]
        restrict(
            self.users["frozen"],
            restriction=Restriction.FROZEN,
            ends_at=self.now + timedelta(days=30),
        )

        with patch("moderation.services.local_endings.due_lifts", return_value=stale):
            self.assertEqual(lift_due_restrictions(now=self.now), 0)

        self.assertEqual(self.restriction_of("frozen"), Restriction.FROZEN)

    def test_only_the_suspension_that_ran_out_erases_its_account(self):
        self.assertEqual(erase_due_suspensions(now=self.now), 1)

        names = set(get_user_model().objects.values_list("username", flat=True))
        self.assertNotIn("suspended", names)
        self.assertIn("waiting", names)
        self.assertIn("frozen", names)

    def test_the_erasure_is_logged_naming_nobody_and_outliving_the_account(self):
        pk = self.users["suspended"].pk

        erase_due_suspensions(now=self.now)

        line = ModerationAction.objects.get(kind=Kind.ACCOUNT_ERASED)
        self.assertEqual((line.by, line.by_label, line.target_label), (None, "", "suspended"))
        self.assertEqual(line.target_ref, f"user:{pk}")

    def test_a_suspension_lifted_while_the_sweep_runs_is_not_erased(self):
        stale = [self.users["suspended"].pk]
        restrict(self.users["suspended"], restriction=Restriction.FROZEN)

        with patch("moderation.services.local_endings.due_erasures", return_value=stale):
            self.assertEqual(erase_due_suspensions(now=self.now), 0)

        self.assertTrue(get_user_model().objects.filter(username="suspended").exists())
        self.assertFalse(ModerationAction.objects.filter(kind=Kind.ACCOUNT_ERASED).exists())

    def test_an_account_that_will_not_go_does_not_stop_the_others(self):
        restrict(self.users["waiting"], restriction=Restriction.SUSPENDED, ends_at=self.now)

        def flaky(user):
            if user.username == "suspended":
                raise RuntimeError("stuck")
            real(user)

        with (
            patch("moderation.services.local_accounts.erase_account", side_effect=flaky),
            self.assertLogs("moderation.services.local_endings", level="ERROR"),
        ):
            self.assertEqual(erase_due_suspensions(now=self.now), 1)

        self.assertFalse(get_user_model().objects.filter(username="waiting").exists())
        self.assertTrue(get_user_model().objects.filter(username="suspended").exists())
        self.assertEqual(ModerationAction.objects.filter(kind=Kind.ACCOUNT_ERASED).count(), 1)

    @override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
    def test_the_suspension_task_erases_through_the_same_path(self):
        self.assertEqual(erase_suspended_accounts(), 1)
        self.assertFalse(FediActor.objects.filter(user__username="suspended").exists())
