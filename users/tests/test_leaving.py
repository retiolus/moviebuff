"""A member deleting their own account: hidden as a suspended one, called off by them alone."""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity, FediDelivery, FediFollower
from fedi.tasks import deliver_activity
from fedi.tests.test_member_restrictions import follow
from moderation.models import Capability, DecisionKind, ModerationAction
from moderation.services.local_accounts import MemberLeaving, member_decide, member_erase
from moderation.services.local_endings import erase_due_suspensions
from moderation.tests.harness import a_role, staff
from notifications.tests.harness import a_member
from users.models import SUSPENSION_GRACE, Restriction, UserProfile
from users.services_restrictions import (
    KeptBackByModerators,
    MemberIsLeaving,
    leave,
    lift,
    restrict,
    stay,
)
from users.tests.test_two_factor import two_factor_on

BOB = "https://peer.example/users/bob"
AS2_JSON = "application/activity+json"
SENT = SimpleNamespace(status_code=202, text="")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class LeavingTestCase(TestCase):
    """Alice leaves; Dave follows her here, and Bob elsewhere."""

    def setUp(self):
        cache.clear()
        self.alice = a_member("alice", display_name="Alice A.")
        self.dave = a_member("dave")
        follow(self.dave, self.alice)
        self.bob = FediFollower.objects.create(
            actor=self.alice.fediactor,
            remote_actor_id=BOB,
            inbox=f"{BOB}/inbox",
            state=FediFollower.ACCEPTED,
        )
        self.queued = patch("fedi.tasks.deliver_activity.delay").start()
        self.addCleanup(patch.stopall)
        self.client.force_login(self.alice)

    def ask_to_leave(self, **fields):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("account_leave"), {"password": "pwd", **fields})

    def call_off(self):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("account_leaving_cancel"))

    def profile(self):
        return UserProfile.objects.get(user=self.alice)

    def standing_updates(self):
        return FediActivity.objects.filter(
            actor=self.alice.fediactor, type="Update", payload__object__type="Person"
        ).order_by("created_at", "pk")

    def delivered(self, activity):
        delivery, _ = FediDelivery.objects.get_or_create(activity=activity, follower=self.bob)
        with patch("fedi.tasks.post_activity", return_value=SENT) as posted:
            deliver_activity(activity.id, self.bob.id, delivery.id)
        return posted.called


class AskingTests(LeavingTestCase):
    def test_the_password_hides_the_account_until_the_end_of_the_grace(self):
        before = timezone.now()

        response = self.ask_to_leave()

        self.assertRedirects(response, reverse("account_leaving"), fetch_redirect_response=False)
        profile = self.profile()
        self.assertEqual(profile.restriction, Restriction.LEAVING)
        self.assertGreaterEqual(profile.restriction_ends_at, before + SUSPENSION_GRACE)
        page = self.client.get(reverse("account_leaving"))
        self.assertContains(page, reverse("account_leaving_cancel"))

    def test_a_wrong_password_changes_nothing(self):
        response = self.ask_to_leave(password="wrong")

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "That is not your password.", status_code=400)
        self.assertEqual(self.profile().restriction, "")

    def test_with_two_step_sign_in_a_code_is_asked_too(self):
        _, codes = two_factor_on(self.alice)

        without = self.ask_to_leave()
        self.assertEqual(without.status_code, 400)
        wrong = self.ask_to_leave(code="00000000")
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(self.profile().restriction, "")

        right = self.ask_to_leave(code=codes[0])

        self.assertRedirects(right, reverse("account_leaving"), fetch_redirect_response=False)
        self.assertEqual(self.profile().restriction, Restriction.LEAVING)

    def test_a_member_the_moderators_keep_back_is_told_why_and_stays_as_they_set(self):
        restrict(self.alice, restriction=Restriction.LIMITED)

        page = self.client.get(reverse("account_leave"))
        self.assertContains(page, "limited by the moderators")
        self.assertNotContains(page, 'name="password"')
        response = self.ask_to_leave()

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.profile().restriction, Restriction.LIMITED)
        restrict(self.alice, restriction=Restriction.SUSPENDED)
        with self.assertRaises(KeptBackByModerators):
            leave(self.alice)

    def test_the_security_panel_leads_to_it(self):
        page = self.client.get(reverse("settings"), {"tab": "security"})

        self.assertContains(page, reverse("account_leave"))


class HiddenTests(LeavingTestCase):
    def test_hidden_as_a_suspended_member_is(self):
        post = FediActivity.objects.create(
            actor=self.alice.fediactor,
            ap_id=f"https://example.com/activities/{uuid.uuid4()}",
            type="Create",
            payload={"type": "Create", "object": {"type": "Note"}},
        )

        self.ask_to_leave()

        self.client.force_login(self.dave)
        self.assertEqual(self.client.get(reverse("actor", args=["alice"])).status_code, 404)
        document = self.client.get(reverse("actor", args=["alice"]), HTTP_ACCEPT=AS2_JSON).json()
        self.assertIs(document["suspended"], True)
        self.assertNotIn("name", document)
        update = self.standing_updates().get()
        self.assertIs(update.payload["object"]["suspended"], True)
        self.assertTrue(self.delivered(update))
        self.assertFalse(self.delivered(post))

    def test_calling_it_off_puts_the_account_back_and_says_so_to_its_followers(self):
        self.ask_to_leave()
        hidden = self.standing_updates().get()

        response = self.call_off()

        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        self.assertEqual(self.profile().restriction, "")
        whole = self.standing_updates().last()
        self.assertNotEqual(whole, hidden)
        self.assertEqual(whole.payload["object"]["name"], "Alice A.")
        self.assertNotIn("suspended", whole.payload["object"])
        self.assertTrue(self.delivered(whole))

    def test_calling_off_lifts_nothing_the_moderators_set(self):
        restrict(self.alice, restriction=Restriction.LIMITED)

        self.call_off()

        self.assertEqual(self.profile().restriction, Restriction.LIMITED)


class WhereTheStateIsWrittenTests(LeavingTestCase):
    """The refusal holds where the row is written, read under the lock taken by key: a check
    made before it, filtered on the value, would not wait for a leaving not yet committed."""

    def test_nothing_but_the_member_replaces_or_clears_a_leaving(self):
        self.ask_to_leave()

        for restriction in (Restriction.LIMITED, Restriction.FROZEN, Restriction.SUSPENDED):
            with self.subTest(restriction=restriction), self.assertRaises(MemberIsLeaving):
                restrict(self.alice, restriction=restriction)
        with self.assertRaises(MemberIsLeaving):
            lift(self.alice)
        self.assertFalse(lift(self.alice, only=Restriction.LIMITED))
        self.assertEqual(self.profile().restriction, Restriction.LEAVING)
        self.assertTrue(stay(self.alice))
        self.assertEqual(self.profile().restriction, "")


class WhatTheLeavingMemberReachesTests(LeavingTestCase):
    def test_only_their_notice_their_leaving_page_and_their_security(self):
        self.ask_to_leave()

        for name in ("home", "settings", "my_movies"):
            response = self.client.get(reverse(name))
            self.assertRedirects(
                response, reverse("account_standing"), fetch_redirect_response=False
            )
        for name in ("account_leaving", "account_standing", "password_change"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)

    def test_a_suspended_member_cannot_reach_the_leaving_pages(self):
        restrict(self.alice, restriction=Restriction.SUSPENDED)

        response = self.call_off()

        self.assertRedirects(response, reverse("account_standing"), fetch_redirect_response=False)
        self.assertEqual(self.profile().restriction, Restriction.SUSPENDED)


class ModeratorsTests(LeavingTestCase):
    def setUp(self):
        super().setUp()
        self.mod = staff(
            "mod",
            a_role("Moderators", 10, Capability.MANAGE_USERS, Capability.DELETE_USER_DATA),
        )
        self.ask_to_leave()

    def test_a_moderator_cannot_lift_it_nor_set_anything_else_in_its_place(self):
        for kind in (DecisionKind.LIFT, DecisionKind.LIMIT, DecisionKind.SUSPEND):
            with self.assertRaises(MemberLeaving):
                member_decide(by=self.mod, user=self.alice, kind=kind)
        self.client.force_login(self.mod)
        url = reverse("moderation_local_decide", args=["alice", DecisionKind.LIFT])
        response = self.client.post(url, {"reason": ""})

        self.assertRedirects(
            response,
            reverse("moderation_local_account", args=["alice"]),
            fetch_redirect_response=False,
        )
        self.assertEqual(self.profile().restriction, Restriction.LEAVING)
        page = self.client.get(reverse("moderation_accounts"), {"scope": "local"})
        self.assertContains(page, "Leaving")

    def test_whoever_may_erase_accounts_can_erase_it_at_once(self):
        with self.captureOnCommitCallbacks(execute=True):
            member_erase(by=self.mod, user=self.alice)

        self.assertFalse(get_user_model().objects.filter(username="alice").exists())

    def test_the_sweep_erases_it_once_the_grace_has_passed_and_logs_why(self):
        ends_at = self.profile().restriction_ends_at

        self.assertEqual(erase_due_suspensions(now=ends_at - timedelta(minutes=1)), 0)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(erase_due_suspensions(now=ends_at), 1)

        self.assertFalse(get_user_model().objects.filter(username="alice").exists())
        line = ModerationAction.objects.get(kind=ModerationAction.Kind.ACCOUNT_ERASED)
        self.assertIsNone(line.by)
        self.assertEqual(line.data, {"automatic": True, "leaving": True})
