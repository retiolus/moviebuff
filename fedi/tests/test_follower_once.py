"""One peer following one account is one row, and the database holds it to that."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings

from fedi.models import FediActivity, FediDelivery, FediFollower
from fedi.utils import enqueue_fanout

PEER = "https://remote.example/users/bob"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class OneFollowerPerActorTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor

    def make_follower(self):
        return FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=PEER,
            inbox=f"{PEER}/inbox",
            state=FediFollower.ACCEPTED,
        )

    def test_the_pair_cannot_have_a_second_row(self):
        self.make_follower()

        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_follower()

    def test_a_second_request_finds_the_row_rather_than_raising(self):
        # Once two rows existed, the ``get`` inside ``get_or_create`` matched
        # both and threw: the peer's next Follow could not be answered at all.
        first = self.make_follower()

        found, created = FediFollower.objects.get_or_create(actor=self.actor, remote_actor_id=PEER)

        self.assertFalse(created)
        self.assertEqual(found.pk, first.pk)

    def test_a_post_reaches_the_peer_once(self):
        self.make_follower()
        activity = FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/activities/1",
            type="Create",
            payload={"id": "https://example.com/activities/1", "type": "Create"},
        )

        with patch("fedi.tasks.deliver_activity.delay"):
            enqueue_fanout(activity)

        self.assertEqual(FediDelivery.objects.filter(activity=activity).count(), 1)

    def test_two_peers_following_the_same_account_are_two_rows(self):
        self.make_follower()
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://remote.example/users/carol",
            inbox="https://remote.example/users/carol/inbox",
        )

        self.assertEqual(FediFollower.objects.count(), 2)

    def test_one_peer_following_two_accounts_is_two_rows(self):
        User = get_user_model()
        other = User.objects.create_user(username="dave", password="pwd")
        self.make_follower()
        FediFollower.objects.create(
            actor=other.fediactor, remote_actor_id=PEER, inbox=f"{PEER}/inbox"
        )

        self.assertEqual(FediFollower.objects.count(), 2)
