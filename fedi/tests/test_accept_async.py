import json
from unittest.mock import patch

from django.test import TestCase, RequestFactory, override_settings

import django
from django.core.management import call_command

django.setup()
call_command("migrate", run_syncdb=True, verbosity=0)

from fedi.models import FediFollower, FediActivity, FediDelivery
from fedi.views import inbox
from fedi.tasks import process_inbox_activity

AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AcceptAsyncTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor_id = self.user.fediactor.actor_id
        self.remote_actor = "https://remote.example/users/bob"
        self.remote_inbox = "https://remote.example/inbox"

    @patch("fedi.utils.requests.get")
    @patch("django.db.transaction.on_commit", lambda f: f())
    @patch("fedi.tasks.deliver_activity.delay")
    def test_accept_queued(self, mock_delay, mock_get):
        mock_get.return_value.json.return_value = {"inbox": self.remote_inbox}
        mock_get.return_value.raise_for_status.return_value = None
        follow = {
            "type": "Follow",
            "id": "https://remote.example/follow/1",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        rf = RequestFactory()
        req = rf.post(
            f"/users/alice/inbox",
            json.dumps(follow),
            content_type=AP_CT,
            HTTP_SIGNATURE="sig",
        )
        with patch("fedi.tasks.verify_http_signature") as mock_verify, patch(
            "fedi.views.process_inbox_activity.delay"
        ) as mock_proc:
            mock_verify.return_value = (
                {"id": self.remote_actor}, f"{self.remote_actor}#main-key"
            )
            mock_proc.side_effect = lambda aid: process_inbox_activity(aid)
            resp = inbox(req, "alice")
        self.assertEqual(resp.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.ACCEPTED)
        act = FediActivity.objects.get()
        delivery = FediDelivery.objects.get()
        self.assertEqual(delivery.activity_id, act.id)
        mock_delay.assert_called_once_with(act.id, follower.id)
