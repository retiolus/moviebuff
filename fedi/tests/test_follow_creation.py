import json
from unittest.mock import patch

from django.test import TestCase, RequestFactory, override_settings
from django.core.exceptions import ImproperlyConfigured

from fedi.actors.services import create_following
from fedi.models import FediFollowing, FediFollower
from fedi.views import inbox


AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


class ImmediateThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}

    def start(self):
        if self.target:
            self.target(*self.args, **self.kwargs)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FollowCreationTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        self.alice = User.objects.create_user(username="alice", password="pwd")
        self.bob = User.objects.create_user(username="bob", password="pwd")
        profile = self.alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        profile = self.bob.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.alice_actor = self.alice.fediactor
        self.bob_actor = self.bob.fediactor

    def _resp(self, data, status=200):
        class _Resp:
            def __init__(self, data, status):
                self._data = data
                self.status_code = status

            def json(self):
                return self._data

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise Exception("error")

        return _Resp(data, status)

    @patch("fedi.actors.services.post_activity")
    def test_local_follow_creates_records(self, mock_post):
        create_following(self.alice_actor, self.bob_actor.actor_id)
        self.assertEqual(FediFollowing.objects.count(), 1)
        self.assertEqual(FediFollower.objects.count(), 1)
        following = FediFollowing.objects.get()
        follower = FediFollower.objects.get()
        self.assertEqual(following.state, FediFollowing.ACCEPTED)
        self.assertEqual(follower.state, FediFollower.ACCEPTED)
        mock_post.assert_not_called()

    @patch("fedi.actors.services.post_activity")
    @patch("fedi.actors.services.fetch_actor")
    def test_remote_follow_waits_accept(self, mock_fetch, mock_post):
        mock_fetch.return_value = {"inbox": "https://remote.example/inbox"}
        remote = "https://remote.example/users/charlie"
        create_following(self.alice_actor, remote)
        mock_post.assert_called_once()
        following = FediFollowing.objects.get()
        self.assertEqual(following.state, FediFollowing.PENDING)

        accept = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "type": "Accept",
            "actor": remote,
            "object": {
                "type": "Follow",
                "actor": self.alice_actor.actor_id,
                "object": remote,
            },
        }
        rf = RequestFactory()
        req = rf.post(
            "/users/alice/inbox",
            data=json.dumps(accept),
            content_type=AP_CT,
            HTTP_SIGNATURE="sig",
        )
        with patch("fedi.views.verify_http_signature") as mock_verify:
            mock_verify.return_value = ({"id": remote}, f"{remote}#main-key")
            resp = inbox(req, "alice")
        self.assertEqual(resp.status_code, 202)
        following.refresh_from_db()
        self.assertEqual(following.state, FediFollowing.ACCEPTED)

    @patch("fedi.actors.services.post_activity")
    @patch("fedi.actors.services.fetch_actor")
    def test_remote_follow_uses_absolute_urls(self, mock_fetch, mock_post):
        """IDs MUST be absolute IRIs (ActivityStreams 2.0 §3.1)."""
        mock_fetch.return_value = {"inbox": "https://remote.example/inbox"}

        captured = {}

        def fake_post(actor, url, activity):
            body = json.dumps(activity).encode()
            from fedi.utils import build_signed_headers

            headers, _ = build_signed_headers(actor, url, body)
            captured["activity"] = activity
            captured["headers"] = headers

        mock_post.side_effect = fake_post
        remote = "https://remote.example/users/charlie"
        create_following(self.alice_actor, remote)

        follow = captured["activity"]
        self.assertTrue(follow["actor"]["id"].startswith("https://"))
        self.assertTrue(follow["actor"]["url"].startswith("https://"))
        sig = captured["headers"]["Signature"]
        self.assertIn('keyId="https://example.com/users/alice#main-key"', sig)
        self.assertEqual(captured["headers"]["Content-Type"], AP_CT)
        self.assertEqual(captured["headers"]["Accept"], AP_CT)

    @patch("fedi.views.threading.Thread", ImmediateThread)
    @patch("fedi.views.requests.post")
    @patch("fedi.views.fetch_actor")
    def test_incoming_follow_accepts_non_moviebuff(self, mock_fetch, mock_post):
        mock_fetch.return_value = {"inbox": "https://remote.example/inbox"}
        mock_post.return_value = self._resp({}, 202)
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
        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.ACCEPTED)

    @patch("fedi.views.threading.Thread", ImmediateThread)
    @patch("fedi.views.requests.post")
    @patch("fedi.views.fetch_actor")
    def test_incoming_follow_accepts_moviebuff(self, mock_fetch, mock_post):
        mock_fetch.return_value = {"inbox": "https://remote.example/inbox"}
        mock_post.return_value = self._resp({}, 202)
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
        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.ACCEPTED)


@override_settings(ACTIVITYPUB_DOMAIN="example.com")
class InvalidDomainTests(TestCase):
    def test_absolute_url_invalid_domain(self):
        from fedi.utils import absolute_url

        with self.assertRaises(ImproperlyConfigured):
            absolute_url("/foo")
