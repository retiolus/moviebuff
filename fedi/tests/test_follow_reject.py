import json
from unittest.mock import patch

from django.test import RequestFactory, TestCase, override_settings

from fedi.models import FediActivity, FediDelivery, FediFollower
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE, actor_response, resolving_publicly
from fedi.views import inbox

AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class RejectFollowTests(TestCase):
    """Server SHOULD send Reject on bad Follow (ActivityPub §7.5)."""

    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor_id = cls.user.fediactor.actor_id
        cls.remote_actor = "https://remote.example/users/bob"
        cls.remote_inbox = "https://remote.example/inbox"

    @patch("fedi.utils.dialling.get")
    @patch("django.db.transaction.on_commit", lambda f: f())
    @patch("fedi.tasks.deliver_activity.delay")
    def test_reject_sent(self, mock_delay, mock_get):
        mock_get.return_value = actor_response({"type": "Person", "inbox": self.remote_inbox})
        follow = {
            "type": "Follow",
            "id": "https://remote.example/follow/1",
            "actor": self.remote_actor,
            "object": "https://example.com/users/other",
        }
        rf = RequestFactory()
        req = rf.post(
            "/users/alice/inbox",
            json.dumps(follow),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            resolving_publicly(),
            patch("fedi.tasks.verify_http_signature") as mock_verify,
            patch("fedi.views.process_inbox_activity.delay") as mock_proc,
        ):
            mock_verify.return_value = ({"id": self.remote_actor}, f"{self.remote_actor}#main-key")
            mock_proc.side_effect = lambda aid: process_inbox_activity(aid)
            resp = inbox(req, "alice")
        self.assertEqual(resp.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.BLOCKED)
        act = FediActivity.objects.get()
        self.assertEqual(act.type, "Reject")
        delivery = FediDelivery.objects.get()
        self.assertEqual(delivery.activity_id, act.id)
        mock_delay.assert_called_once_with(act.id, follower.id)
