import json
from unittest.mock import patch, MagicMock

from django.test import TestCase, RequestFactory, override_settings


class ImmediateThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}

    def start(self):
        if self.target:
            self.target(*self.args, **self.kwargs)

from fedi.utils import post_activity
from fedi.views import inbox

AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class DebugLoggingTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        self.alice = User.objects.create_user(username="alice", password="pwd")
        profile = self.alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.alice_actor = self.alice.fediactor

    def _resp(self, status=202):
        class _Resp:
            def __init__(self, status):
                self.status_code = status
                self.text = ""
        return _Resp(status)

    @patch("fedi.utils.requests.post")
    @patch("fedi.utils.logging.getLogger")
    def test_post_activity_logs_request(self, mock_get_logger, mock_post):
        mock_post.return_value = self._resp()
        logger = MagicMock()
        mock_get_logger.return_value = logger
        activity = {"type": "Test", "actor": self.alice_actor.actor_id}
        url = "https://remote.example/inbox"

        post_activity(self.alice_actor, url, activity)

        logger.debug.assert_called_once()
        args, kwargs = logger.debug.call_args
        extra = kwargs.get("extra", {})
        self.assertEqual(extra.get("target_url"), url)
        self.assertEqual(json.loads(extra.get("body")), activity)
        self.assertIn("Signature", extra.get("headers", {}))
        self.assertNotIn(self.alice_actor.private_key_pem, json.dumps(extra))

    @patch("fedi.views.requests.post")
    @patch("fedi.views.logging.getLogger")
    @patch("fedi.views.is_moviebuff_actor", return_value=True)
    @patch("fedi.views.fetch_actor")
    @patch("fedi.views.threading.Thread", new=ImmediateThread)
    def test_accept_follow_logs_request(
        self, mock_fetch, mock_mb, mock_get_logger, mock_post
    ):
        mock_fetch.return_value = {"inbox": "https://remote.example/inbox"}
        mock_post.return_value = self._resp()
        logger = MagicMock()
        mock_get_logger.return_value = logger
        remote = "https://remote.example/users/charlie"
        follow = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://remote.example/follows/1",
            "type": "Follow",
            "actor": remote,
            "object": self.alice_actor.actor_id,
        }
        rf = RequestFactory()
        req = rf.post(
            "/users/alice/inbox",
            data=json.dumps(follow),
            content_type=AP_CT,
            HTTP_SIGNATURE="sig",
        )
        with patch("fedi.views.verify_http_signature") as mock_verify:
            mock_verify.return_value = ({"id": remote}, f"{remote}#main-key")
            resp = inbox(req, "alice")
        self.assertEqual(resp.status_code, 202)

        logger.debug.assert_called_once()
        args, kwargs = logger.debug.call_args
        extra = kwargs.get("extra", {})
        self.assertEqual(extra.get("target_url"), "https://remote.example/inbox")
        body = json.loads(extra.get("body"))
        self.assertEqual(body.get("type"), "Accept")
        self.assertIn("Signature", extra.get("headers", {}))
        self.assertNotIn(self.alice_actor.private_key_pem, json.dumps(extra))
