from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.models import FediActivity, FediDelivery, FediFollower
from fedi.utils import enqueue_fanout


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FanoutAsyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor

    @patch("fedi.tasks.deliver_activity")
    def test_enqueue_fanout_queues_deliveries(self, task_mock):
        task_mock.delay = MagicMock()
        follower = FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://remote.example/actor",
            inbox="https://remote.example/inbox",
            shared_inbox="",
            state=FediFollower.ACCEPTED,
        )
        activity = FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/activities/1",
            type="Note",
            payload={"id": "https://example.com/activities/1", "type": "Note"},
        )
        count = enqueue_fanout(activity)
        self.assertEqual(count, 1)
        task_mock.assert_not_called()
        delivery = FediDelivery.objects.get(activity=activity, follower=follower)
        # The row is named: an activity that has been rewritten holds one per
        # fanout, and the send has to answer for the one it was raised with.
        task_mock.delay.assert_called_once_with(activity.id, follower.id, delivery.id)
        self.assertEqual(delivery.status, FediDelivery.QUEUED)
