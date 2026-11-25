"""A post taken back is taken back from every server that holds it.

Takahe fetches the post a reaction names, so the ``Delete`` also reaches reacting accounts.
"""

from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediAddressedInbox,
    FediFollower,
    FediLike,
    FediReply,
    FediShare,
)
from fedi.services.domains import SUSPEND, block_domain
from fedi.services.notes import withdraw_note, withdraw_note_at
from fedi.tasks import send_to_actor
from notifications.tests.harness import a_member, a_post

BOB = "https://peer.example/users/bob"
CAROL = "https://other.example/users/carol"
DAN = "https://third.example/users/dan"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AWithdrawalReachesWhoReactedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.actor = cls.alice.fediactor
        cls.note_id = a_post(cls.alice)
        cls.act = FediActivity.objects.get(payload__object__id=cls.note_id)

    def like(self, actor_id, n=1):
        FediLike.objects.create(
            parent_note_id=self.note_id,
            ap_id=f"{actor_id}#likes/{n}",
            actor_id=actor_id,
            raw={},
        )

    def boost(self, actor_id):
        FediShare.objects.create(
            parent_note_id=self.note_id,
            ap_id=f"{actor_id}/statuses/1/activity",
            actor_id=actor_id,
            raw={},
        )

    def answer(self, actor_id):
        FediReply.objects.create(
            parent=self.act,
            parent_note_id=self.note_id,
            ap_id=f"{actor_id}/statuses/2",
            author_actor_id=actor_id,
            published=timezone.now(),
            raw={},
        )

    def follower(self, actor_id):
        return FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=actor_id,
            inbox=f"{actor_id}/inbox",
            state=FediFollower.ACCEPTED,
        )

    def withdraw(self):
        """Withdraw the post, and return the accounts told directly and the followers fanned to."""
        with (
            patch("fedi.tasks.send_to_actor.delay") as told,
            patch("fedi.tasks.deliver_activity.delay") as fanned,
            self.captureOnCommitCallbacks(execute=True),
        ):
            withdraw_note(self.alice, self.act, self.note_id)
        return told, fanned

    def test_a_withdrawal_reaches_who_liked_boosted_or_answered(self):
        self.like(BOB)
        self.boost(CAROL)
        self.answer(DAN)

        told, _ = self.withdraw()

        self.assertEqual({call.args[1] for call in told.call_args_list}, {BOB, CAROL, DAN})
        self.act.refresh_from_db()
        for call in told.call_args_list:
            self.assertEqual(call.args[0], self.actor.id)
            self.assertEqual(call.args[2]["type"], "Delete")
            self.assertEqual(call.args[2]["object"], {"id": self.note_id, "type": "Tombstone"})
            self.assertEqual(call.args[2], self.act.payload)

    def test_a_follower_is_told_once(self):
        follower = self.follower(BOB)
        self.like(f"{BOB}/")
        self.boost(CAROL)
        self.like(CAROL, n=2)
        self.like(DAN)
        self.boost(f"{DAN}/")

        told, fanned = self.withdraw()

        self.assertEqual([call.args[1] for call in told.call_args_list], [CAROL, DAN])
        self.assertEqual([call.args[1] for call in fanned.call_args_list], [follower.id])

    def test_a_suspended_server_is_not_told(self):
        self.like(BOB)
        self.like(CAROL)
        block_domain(domain="peer.example", severity=SUSPEND)

        told, _ = self.withdraw()

        self.assertEqual([call.args[1] for call in told.call_args_list], [CAROL])

    def test_this_servers_accounts_are_not_posted_to(self):
        bea = a_member("bea")
        self.like(bea.fediactor.actor_id)
        self.answer(bea.fediactor.actor_id)

        told, _ = self.withdraw()

        told.assert_not_called()

    def test_federation_off_tells_nobody(self):
        self.like(BOB)
        profile = self.alice.userprofile
        profile.fedi_enabled = False
        profile.save()

        told, fanned = self.withdraw()

        told.assert_not_called()
        fanned.assert_not_called()

    def test_each_reactors_inbox_is_kept_for_the_farewell(self):
        self.like(BOB)

        told, _ = self.withdraw()
        (call,) = told.call_args_list
        with (
            patch("fedi.tasks.fetch_actor", return_value={"id": BOB, "inbox": f"{BOB}/inbox"}),
            patch("fedi.tasks.post_activity") as posted,
        ):
            posted.return_value.status_code = 202
            send_to_actor.run(*call.args)

        self.assertEqual(posted.call_args.args[1], f"{BOB}/inbox")
        self.assertEqual(
            list(
                FediAddressedInbox.objects.filter(actor=self.actor).values_list("inbox", flat=True)
            ),
            [f"{BOB}/inbox"],
        )

    def test_deleting_from_the_card_menu_tells_them_too(self):
        self.follower(CAROL)
        self.like(BOB)
        self.boost(CAROL)
        self.client.force_login(self.alice)

        with (
            patch("fedi.tasks.send_to_actor.delay") as told,
            patch("fedi.tasks.deliver_activity.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(reverse("delete_activity", args=["alice"]), {"note_id": self.note_id})

        notice = FediActivity.objects.get(type="Delete")
        self.assertEqual([call.args[1] for call in told.call_args_list], [BOB])
        self.assertEqual(told.call_args.args[2], notice.payload)
        self.assertEqual(notice.payload["object"], {"id": self.note_id, "type": "Tombstone"})

    def test_federation_off_the_menu_takes_the_post_down_and_tells_nobody(self):
        self.follower(CAROL)
        profile = self.alice.userprofile
        profile.fedi_enabled = False
        profile.save()
        self.client.force_login(self.alice)

        with (
            patch("fedi.tasks.deliver_activity.delay") as fanned,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(reverse("delete_activity", args=["alice"]), {"note_id": self.note_id})

        self.act.refresh_from_db()
        self.assertIsNotNone(self.act.deleted_at)
        self.assertFalse(FediActivity.objects.filter(type="Delete").exists())
        fanned.assert_not_called()

    @override_settings(ACTIVITYPUB_ENABLED=False)
    def test_federation_off_on_the_server_the_menu_takes_the_post_down_and_tells_nobody(self):
        self.follower(CAROL)
        self.like(BOB)
        self.client.force_login(self.alice)

        with (
            patch("fedi.tasks.send_to_actor.delay") as told,
            patch("fedi.tasks.deliver_activity.delay") as fanned,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(reverse("delete_activity", args=["alice"]), {"note_id": self.note_id})

        self.act.refresh_from_db()
        self.assertIsNotNone(self.act.deleted_at)
        self.assertFalse(FediActivity.objects.filter(type="Delete").exists())
        told.assert_not_called()
        fanned.assert_not_called()

    def test_a_post_deleted_from_the_menu_is_no_longer_served(self):
        self.client.force_login(self.alice)
        with (
            patch("fedi.tasks.deliver_activity.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(reverse("delete_activity", args=["alice"]), {"note_id": self.note_id})

        response = self.client.get(self.note_id, headers={"accept": "application/activity+json"})

        self.assertEqual(response.status_code, 404)

    def test_a_post_deleted_twice_from_the_menu_is_withdrawn_once(self):
        self.follower(CAROL)
        self.client.force_login(self.alice)

        with (
            patch("fedi.tasks.deliver_activity.delay") as fanned,
            self.captureOnCommitCallbacks(execute=True),
        ):
            first, again = (
                self.client.post(
                    reverse("delete_activity", args=["alice"]),
                    {"note_id": self.note_id},
                    follow=True,
                )
                for _ in range(2)
            )

        self.assertEqual(FediActivity.objects.filter(type="Delete").count(), 1)
        self.assertEqual(fanned.call_count, 1)
        self.assertContains(first, "Activity deleted and federated.")
        self.assertContains(again, "This post is no longer here.")

    def test_a_post_withdrawn_once_is_not_withdrawn_again(self):
        self.follower(CAROL)
        self.like(BOB)
        self.withdraw()

        with (
            patch("fedi.tasks.send_to_actor.delay") as told,
            patch("fedi.tasks.deliver_activity.delay") as fanned,
            self.captureOnCommitCallbacks(execute=True),
        ):
            withdraw_note_at(self.alice, self.note_id)

        told.assert_not_called()
        fanned.assert_not_called()

    def test_somebody_else_s_post_named_from_the_menu_tells_its_reactors_nothing(self):
        self.like(BOB)
        bea = a_member("bea")
        self.client.force_login(bea)

        with (
            patch("fedi.tasks.send_to_actor.delay") as told,
            patch("fedi.tasks.deliver_activity.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(reverse("delete_activity", args=["bea"]), {"note_id": self.note_id})

        told.assert_not_called()
