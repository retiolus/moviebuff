"""Following an account is a yes or a no, and the database holds it to that."""

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings

from fedi.actors.services import create_following
from fedi.models import FediFollowing


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class OneFollowingPerTargetTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor
        cls.target = "https://remote.example/users/bob"

    def test_the_pair_cannot_have_a_second_row(self):
        FediFollowing.objects.create(actor=self.actor, remote_actor_id=self.target)

        with self.assertRaises(IntegrityError), transaction.atomic():
            FediFollowing.objects.create(actor=self.actor, remote_actor_id=self.target)

    def test_asking_twice_sends_the_peer_one_follow_and_not_two(self):
        # Two clicks landing together. The second must not mint a Follow of its
        # own: an Undo names one id, and the peer would keep the other request.
        first = create_following(self.actor, self.target)
        second = create_following(self.actor, self.target)

        self.assertEqual(FediFollowing.objects.count(), 1)
        self.assertEqual(second.pk, first.pk)
        self.assertEqual(second.follow_ap_id, first.follow_ap_id)
        self.assertTrue(second.follow_ap_id)

    def test_a_request_that_never_got_an_id_is_given_one(self):
        # Written before the id was minted as the row was born.
        FediFollowing.objects.create(actor=self.actor, remote_actor_id=self.target, follow_ap_id="")

        following = create_following(self.actor, self.target)

        self.assertTrue(following.follow_ap_id.startswith(f"{self.actor.actor_id}/follows/"))

    def test_following_two_accounts_is_two_rows_still(self):
        create_following(self.actor, self.target)
        create_following(self.actor, "https://remote.example/users/carol")

        self.assertEqual(FediFollowing.objects.count(), 2)
