import base64
import hashlib
import json
import time
import uuid
from unittest.mock import patch, Mock
from urllib.parse import urlparse
from email.utils import formatdate

import requests
from moviebuff.logs import set_request_id, request_id_var
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.core.cache import cache
from django.utils import timezone
from movies.models import Movie

from fedi.models import (
    FediActivity,
    FediFollower,
    FediFollowing,
    FediReply,
    FediLike,
    FediShare,
    FediRemoteActivity,
    FediRemoteActor,
)
from fedi.utils import build_signed_headers, parse_signature_header
from fedi.views import inbox, shared_inbox, note_likes, note_shares
from fedi.log import FediJsonFormatter


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    TMDB_API_KEY="dummy",
)
class InboxTests(TestCase):
    def setUp(self):
        cache.clear()
        patcher = patch("fedi.views.is_moviebuff_actor", return_value=True)
        self.addCleanup(patcher.stop)
        patcher.start()
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor_id = self.user.fediactor.actor_id

        # remote actor setup
        self.remote_actor = "https://remote.example/users/bob"
        self.remote_inbox = "https://remote.example/users/bob/inbox"
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.remote_private_pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        self.remote_public_pem = key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        self.actor_json = {
            "id": self.remote_actor,
            "inbox": self.remote_inbox,
            "publicKey": {
                "id": f"{self.remote_actor}#main-key",
                "owner": self.remote_actor,
                "publicKeyPem": self.remote_public_pem,
            },
        }

    def _signed_headers(
        self,
        body: bytes,
        target: str = "http://testserver/users/alice/inbox",
        date: str | None = None,
    ):
        class Dummy:
            actor_id = self.remote_actor
            private_key_pem = self.remote_private_pem

        if date is None:
            headers, _ = build_signed_headers(Dummy(), target, body)
            host = urlparse(target).netloc or "testserver"
        else:
            parsed = urlparse(target)
            host = parsed.netloc or "testserver"
            path = parsed.path or "/"
            digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
            signed_string = (
                f"(request-target): post {path}\n"
                f"host: {host}\n"
                f"date: {date}\n"
                f"digest: SHA-256={digest}"
            )
            private_key = serialization.load_pem_private_key(
                self.remote_private_pem.encode(), password=None
            )
            signature = base64.b64encode(
                private_key.sign(
                    signed_string.encode(), padding.PKCS1v15(), hashes.SHA256()
                )
            ).decode()
            headers = {
                "Date": date,
                "Digest": f"SHA-256={digest}",
                "Signature": (
                    f'keyId="{self.remote_actor}#main-key",algorithm="rsa-sha256",'
                    f'headers="(request-target) host date digest",signature="{signature}"'
                ),
            }

        return {
            "HTTP_HOST": host,
            "HTTP_DATE": headers["Date"],
            "HTTP_DIGEST": headers["Digest"],
            "HTTP_SIGNATURE": headers["Signature"],
        }

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_accept(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "id": "https://remote.example/activities/follow1",
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.remote_actor_id, self.remote_actor)
        self.assertEqual(follower.state, FediFollower.ACCEPTED)
        mock_post.assert_called_once()
        call = mock_post.call_args.kwargs
        sent = json.loads(call["data"])
        self.assertEqual(sent["type"], "Accept")
        self.assertIn("id", sent)
        self.assertEqual(sent["object"], follow["id"])

        headers = call["headers"]
        self.assertIn("Date", headers)
        self.assertIn("Digest", headers)
        self.assertIn("Host", headers)
        self.assertIn("Signature", headers)
        self.assertEqual(headers["Host"], "remote.example")

        expected_digest = "SHA-256=" + base64.b64encode(
            hashlib.sha256(call["data"]).digest()
        ).decode()
        self.assertEqual(headers["Digest"], expected_digest)

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_accept_non_moviebuff_actor(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "id": "https://remote.example/activities/follow2",
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with patch("fedi.views.is_moviebuff_actor", return_value=False):
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.remote_actor_id, self.remote_actor)
        self.assertEqual(follower.state, FediFollower.ACCEPTED)
        mock_post.assert_called_once()
        call = mock_post.call_args.kwargs
        sent = json.loads(call["data"])
        self.assertEqual(sent["type"], "Accept")

    @patch("fedi.views.backfill_posts")
    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_accept_triggers_backfill(
        self, mock_get, mock_post, mock_backfill
    ):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "id": "https://remote.example/activities/follow2",
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.ACCEPTED)
        mock_backfill.assert_called_once_with(follower.id)

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_accept_ld_json_profile(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "id": "https://remote.example/activities/follow1",
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox",
            body,
            content_type='application/ld+json; profile="https://www.w3.org/ns/activitystreams"; charset=utf-8',
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.remote_actor_id, self.remote_actor)
        mock_post.assert_called_once()

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_accept_logs(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        request.request_id = "rid-1"
        token = set_request_id("rid-1")
        try:
            with self.assertLogs("fedi", level="INFO") as cm:
                inbox(request, "alice")
        finally:
            request_id_var.reset(token)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {entry["evt"]: entry for entry in logs}
        self.assertIn("inbox.post.received", events)
        self.assertIn("actor.fetch.start", events)
        self.assertIn("actor.fetch.result", events)
        self.assertIn("follow.received", events)
        self.assertIn("accept.build", events)
        self.assertIn("accept.sign", events)
        self.assertIn("accept.send.attempt", events)
        self.assertIn("accept.send.result", events)
        self.assertIn("follower.state.change", events)
        self.assertEqual(
            events["inbox.post.received"]["request_id"],
            events["accept.send.result"]["request_id"],
        )

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_accept_object_dict(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": {"id": self.remote_actor},
            "object": {"id": self.actor_id},
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.remote_actor_id, self.remote_actor)
        self.assertEqual(follower.state, FediFollower.ACCEPTED)
        mock_post.assert_called_once()

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_accept_shared_inbox(self, mock_get, mock_post):
        shared = "https://remote.example/shared/inbox"
        actor_json = {
            "id": self.remote_actor,
            "endpoints": {"sharedInbox": shared},
            "publicKey": {
                "id": f"{self.remote_actor}#main-key",
                "owner": self.remote_actor,
                "publicKeyPem": self.remote_public_pem,
            },
        }
        mock_get.return_value.json.return_value = actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.ACCEPTED)
        self.assertEqual(follower.inbox, shared)
        call = mock_post.call_args
        self.assertEqual(call.args[0], shared)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertEqual(events["accept.send.attempt"]["target_inbox_url"], shared)

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_shared_inbox_forwarding(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
            "to": [self.actor_id],
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body, "http://testserver/inbox")
        rf = RequestFactory()
        request = rf.post("/inbox", body, content_type="application/activity+json")
        request.META.update(headers)
        response = shared_inbox(request)
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.remote_actor_id, self.remote_actor)
        self.assertEqual(follower.state, FediFollower.ACCEPTED)
        mock_post.assert_called_once()

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_shared_inbox_forwarding_ld_json_profile(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
            "to": [self.actor_id],
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body, "http://testserver/inbox")
        rf = RequestFactory()
        request = rf.post(
            "/inbox",
            body,
            content_type='application/ld+json; profile="https://www.w3.org/ns/activitystreams"; charset=utf-8',
        )
        request.META.update(headers)
        response = shared_inbox(request)
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.remote_actor_id, self.remote_actor)
        self.assertEqual(follower.state, FediFollower.ACCEPTED)
        mock_post.assert_called_once()

    @patch("fedi.utils.requests.get")
    def test_shared_inbox_delete_reply_no_recipient(self, mock_get):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        act = FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local",
            type="Create",
            payload={"object": {"id": "https://example.com/notes/local", "type": "Note"}},
        )
        reply_ap_id = "https://remote.example/statuses/1"
        FediReply.objects.create(
            parent=act,
            parent_note_id="https://example.com/notes/local",
            ap_id=reply_ap_id,
            author_actor_id=self.remote_actor,
            published=timezone.now(),
        )

        delete = {
            "id": "https://remote.example/activities/del1",
            "type": "Delete",
            "actor": self.remote_actor,
            "to": ["https://www.w3.org/ns/activitystreams#Public"],
            "object": {
                "id": reply_ap_id,
                "type": "Tombstone",
                "atomUri": reply_ap_id,
            },
        }
        body = json.dumps(delete).encode()
        headers = self._signed_headers(body, "http://testserver/inbox")
        rf = RequestFactory()
        request = rf.post("/inbox", body, content_type="application/activity+json")
        request.META.update(headers)
        response = shared_inbox(request)
        self.assertEqual(response.status_code, 202)
        reply = FediReply.objects.get(ap_id=reply_ap_id)
        self.assertIsNotNone(reply.deleted_at)

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_object_trailing_slash(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id + "/",
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.ACCEPTED)

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_object_wrong_scheme(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id.replace("https://", "http://"),
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.ACCEPTED)

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_object_port_ignored(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id.replace(
                "https://example.com", "https://example.com:8443"
            ),
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.ACCEPTED)

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_object_case_insensitive(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id.replace(
                "https://example.com/users/alice",
                "HTTPS://EXAMPLE.COM/USERS/ALICE",
            ),
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.ACCEPTED)

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_post_timeout(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.side_effect = requests.Timeout()
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        formatter = FediJsonFormatter()
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.PENDING)
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertFalse(events["accept.send.result"]["ok"])

    @patch("fedi.utils.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_reject_when_disabled(self, mock_get, mock_post):
        profile = self.user.userprofile
        profile.fedi_enabled = False
        profile.save()
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(FediFollower.objects.count(), 0)
        mock_post.assert_called_once()
        sent = json.loads(mock_post.call_args.kwargs["data"])
        self.assertEqual(sent["type"], "Reject")

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_reject_actor_mismatch(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": "https://remote.example/users/evil",
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 401)
        mock_post.assert_not_called()

    @patch("fedi.utils.requests.get")
    def test_follow_reject_stale_date(self, mock_get):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        old_date = formatdate(timeval=time.time() - 600, usegmt=True)
        headers = self._signed_headers(body, date=old_date)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 401)

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_undo_follow(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        inbox(request, "alice")
        self.assertEqual(FediFollower.objects.count(), 1)
        mock_post.reset_mock()
        undo = {
            "type": "Undo",
            "actor": self.remote_actor,
            "object": {
                "type": "Follow",
                "actor": self.remote_actor,
                "object": self.actor_id,
            },
        }
        body2 = json.dumps(undo).encode()
        headers2 = self._signed_headers(body2)
        request2 = rf.post(
            "/users/alice/inbox", body2, content_type="application/activity+json"
        )
        request2.META.update(headers2)
        response = inbox(request2, "alice")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediFollower.objects.count(), 0)
        mock_post.assert_not_called()

    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_follow_accept_after_reenable(self, mock_get, mock_post):
        profile = self.user.userprofile
        profile.fedi_enabled = False
        profile.save()
        profile.fedi_enabled = True
        profile.save()
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediFollower.objects.count(), 1)

    def test_missing_signature_rejected(self):
        rf = RequestFactory()
        body = json.dumps({"type": "Ping"}).encode()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 401)

    def test_missing_digest_rejected(self):
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        headers.pop("HTTP_DIGEST", None)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 401)

    @patch("fedi.utils.requests.get")
    def test_actor_fetch_error_returns_401(self, mock_get):
        mock_get.side_effect = requests.RequestException("boom")
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 401)

    @patch("fedi.utils.requests.get")
    def test_bad_content_type_rejected(self, mock_get):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="text/plain"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 415)

    @override_settings(FEDI_INBOX_MAX_BODY=10)
    def test_body_too_large_rejected(self):
        rf = RequestFactory()
        body = b"{" + b"a" * 20 + b"}"
        headers = {}
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 413)

    @override_settings(FEDI_INBOX_RATELIMIT=1)
    @patch("fedi.views.requests.post")
    @patch("fedi.utils.requests.get")
    def test_rate_limited(self, mock_get, mock_post):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_post.return_value.status_code = 202
        follow = {
            "type": "Follow",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        body = json.dumps(follow).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request1 = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request1.META.update(headers)
        response1 = inbox(request1, "alice")
        self.assertEqual(response1.status_code, 202)
        request2 = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request2.META.update(headers)
        response2 = inbox(request2, "alice")
        self.assertEqual(response2.status_code, 429)

    @patch("fedi.utils.requests.get")
    def test_create_note_reply(self, mock_get):
        self.actor_json.update(
            {
                "preferredUsername": "bob",
                "name": "Bob Remote",
                "icon": {"url": "https://remote.example/avatar.png"},
                "url": "https://remote.example/@bob",
            }
        )
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        parent_note_id = "https://example.com/notes/local1"
        parent_activity = FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id = "https://remote.example/notes/reply1"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": parent_note_id,
            "content": (
                "<p>Hello <span class=\"h-card\"><a href=\"https://remote.example/@bob\" "
                "class=\"u-url mention\">@bob@remote.example</a></span>"
                "<script>bad()</script> world</p>"
            ),
            "published": "2025-01-01T12:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create1",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply = FediReply.objects.get()
        self.assertEqual(reply.parent_id, parent_activity.id)
        self.assertEqual(reply.parent_note_id, parent_note_id)
        self.assertEqual(reply.ap_id, note_id)
        self.assertEqual(reply.author_username, "bob")
        self.assertEqual(reply.author_display_name, "Bob Remote")
        self.assertEqual(reply.author_avatar_url, "https://remote.example/avatar.png")

    @patch("fedi.views.TMDbConnector.get_movie_details")
    @patch("fedi.utils.requests.get")
    def test_create_note_with_movie_creates_movie(self, mock_get, mock_tmdb):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        mock_tmdb.return_value = {
            "id": 123,
            "title": "Example Movie",
            "overview": "An example",
            "release_date": "2020-01-01",
            "poster_path": "/poster.jpg",
        }
        note_obj = {
            "id": "https://remote.example/notes/1",
            "type": "Note",
            "movie": {"tmdb_id": 123},
            "content": "hi",
        }
        create = {
            "id": "https://remote.example/activities/create1",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        movie = Movie.objects.get(tmdb_id=123)
        self.assertEqual(movie.title, "Example Movie")
        self.assertEqual(movie.tmdb_poster_path, "/poster.jpg")
        mock_tmdb.assert_called_once_with(123)

    @patch("fedi.utils.requests.get")
    def test_create_reply_to_reply(self, mock_get):
        self.actor_json.update(
            {
                "preferredUsername": "bob",
                "name": "Bob Remote",
                "icon": {"url": "https://remote.example/avatar.png"},
                "url": "https://remote.example/@bob",
            }
        )
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        parent_note_id = "https://example.com/notes/local1"
        parent_activity = FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        parent_reply = FediReply.objects.create(
            ap_id="https://remote.example/notes/reply1",
            parent=parent_activity,
            parent_note_id=parent_note_id,
            author_actor_id=self.remote_actor,
            content_html="<p>Parent</p>",
            in_reply_to=parent_note_id,
            conversation="",
            published=timezone.now(),
        )

        note_id = "https://remote.example/notes/reply2"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": parent_reply.ap_id,
            "content": "<p>Child</p>",
            "published": "2025-01-02T13:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create2",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply = FediReply.objects.get(ap_id=note_id)
        self.assertEqual(reply.parent_id, parent_activity.id)
        self.assertEqual(reply.parent_note_id, parent_note_id)
        self.assertEqual(reply.parent_reply_id, parent_reply.id)
        self.assertEqual(reply.parent_reply_ap_id, parent_reply.ap_id)
        self.assertEqual(reply.depth, 2)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertIn("reply.received", events)
        self.assertEqual(events["reply.received"]["parent_reply_ap_id"], parent_reply.ap_id)
        self.assertEqual(events["reply.received"]["depth"], 2)

    @patch("fedi.utils.requests.get")
    def test_create_reply_to_unknown_reply_is_ignored(self, mock_get):
        self.actor_json.update(
            {
                "preferredUsername": "bob",
                "name": "Bob Remote",
                "icon": {"url": "https://remote.example/avatar.png"},
                "url": "https://remote.example/@bob",
            }
        )
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        # local note exists, but parent reply is unknown
        parent_note_id = "https://example.com/notes/local1"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id = "https://remote.example/notes/reply2"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": "https://remote.example/notes/reply1",
            "content": "<p>Child</p>",
            "published": "2025-01-02T13:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create2",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        self.assertFalse(FediReply.objects.exists())

    @patch("fedi.utils.requests.get")
    def test_delete_note_reply(self, mock_get):
        self.actor_json.update(
            {
                "preferredUsername": "bob",
                "name": "Bob Remote",
                "icon": {"url": "https://remote.example/avatar.png"},
                "url": "https://remote.example/@bob",
            }
        )
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        parent_note_id = "https://example.com/notes/local1"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id = "https://remote.example/notes/reply1"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": parent_note_id,
            "content": "<p>Hello</p>",
            "published": "2025-01-01T12:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create1",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        inbox(request, "alice")
        reply = FediReply.objects.get()

        delete = {
            "id": "https://remote.example/activities/delete1",
            "type": "Delete",
            "actor": self.remote_actor,
            "object": {"type": "Note", "id": note_id},
        }
        body = json.dumps(delete).encode()
        headers = self._signed_headers(body)
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply.refresh_from_db()
        self.assertIsNotNone(reply.deleted_at)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertIn("reply.deleted", events)

    @patch("fedi.utils.requests.get")
    def test_delete_note_reply_tombstone(self, mock_get):
        self.actor_json.update(
            {
                "preferredUsername": "bob",
                "name": "Bob Remote",
                "icon": {"url": "https://remote.example/avatar.png"},
                "url": "https://remote.example/@bob",
            }
        )
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        parent_note_id = "https://example.com/notes/local1"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id = "https://remote.example/notes/reply1"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": parent_note_id,
            "content": "<p>Hello</p>",
            "published": "2025-01-01T12:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create1",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        inbox(request, "alice")
        reply = FediReply.objects.get()

        delete = {
            "id": "https://remote.example/activities/delete1",
            "type": "Delete",
            "actor": self.remote_actor,
            "object": {"type": "Tombstone", "id": note_id},
        }
        body = json.dumps(delete).encode()
        headers = self._signed_headers(body)
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply.refresh_from_db()
        self.assertIsNotNone(reply.deleted_at)

    @patch("fedi.utils.requests.get")
    def test_delete_nested_reply_tombstone_atom_uri(self, mock_get):
        self.actor_json.update(
            {
                "preferredUsername": "bob",
                "name": "Bob Remote",
                "icon": {"url": "https://remote.example/avatar.png"},
                "url": "https://remote.example/@bob",
            }
        )
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        parent_note_id = "https://example.com/notes/local1"
        parent_activity = FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        parent_reply = FediReply.objects.create(
            ap_id="https://remote.example/notes/reply1",
            parent=parent_activity,
            parent_note_id=parent_note_id,
            author_actor_id=self.remote_actor,
            content_html="<p>Parent</p>",
            in_reply_to=parent_note_id,
            conversation="",
            published=timezone.now(),
        )

        note_id = "https://remote.example/notes/reply2"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": parent_reply.ap_id,
            "content": "<p>Child</p>",
            "published": "2025-01-02T13:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create2",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        inbox(request, "alice")
        reply = FediReply.objects.get(ap_id=note_id)

        delete = {
            "id": "https://remote.example/activities/delete1",
            "type": "Delete",
            "actor": self.remote_actor,
            "object": {
                "type": "Tombstone",
                "id": "https://remote.example/activities/delete1#tomb",
                "atomUri": note_id,
            },
        }
        body = json.dumps(delete).encode()
        headers = self._signed_headers(body)
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply.refresh_from_db()
        self.assertIsNotNone(reply.deleted_at)

    @patch("fedi.utils.requests.get")
    def test_reply_update(self, mock_get):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        parent_note_id = "https://example.com/notes/local1"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id = "https://remote.example/notes/reply1"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": parent_note_id,
            "content": "<p>Hello</p>",
            "published": "2025-01-01T12:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create1",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        inbox(request, "alice")
        reply = FediReply.objects.get()

        update = {
            "id": "https://remote.example/activities/update1",
            "type": "Update",
            "actor": self.remote_actor,
            "object": {
                "id": note_id,
                "type": "Note",
                "inReplyTo": parent_note_id,
                "content": "<p>Edited</p>",
                "updated": "2025-01-02T13:00:00Z",
            },
        }
        body = json.dumps(update).encode()
        headers = self._signed_headers(body)
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply.refresh_from_db()
        self.assertEqual(reply.content_html, "<p>Edited</p>")
        self.assertEqual(reply.edit_count, 1)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertIn("reply.updated", events)

    @patch("fedi.utils.requests.get")
    def test_create_note_from_followed_actor_stores_remote_activity(self, mock_get):
        self.actor_json.update(
            {
                "preferredUsername": "bob",
                "name": "Bob Remote",
                "icon": {"url": "https://remote.example/avatar.png"},
            }
        )
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        FediFollowing.objects.create(
            actor=self.user.fediactor,
            remote_actor_id=self.remote_actor,
            state=FediFollowing.ACCEPTED,
        )
        note_obj = {
            "id": "https://remote.example/notes/1",
            "type": "Note",
            "content": "<p>hello</p>",
        }
        create = {
            "id": "https://remote.example/activities/1",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        remote_actor = FediRemoteActor.objects.get()
        self.assertEqual(remote_actor.id, self.remote_actor)
        self.assertEqual(remote_actor.username, "bob")
        self.assertEqual(remote_actor.display_name, "Bob Remote")
        self.assertEqual(remote_actor.avatar_url, "https://remote.example/avatar.png")
        activity = FediRemoteActivity.objects.get()
        self.assertEqual(activity.ap_id, "https://remote.example/activities/1")
        self.assertEqual(activity.remote_actor_id, remote_actor.id)
        self.assertEqual(activity.type, "Create")

    @patch("fedi.utils.requests.get")
    def test_create_note_reply_not_stored_remote_activity(self, mock_get):
        self.actor_json.update(
            {
                "preferredUsername": "bob",
                "name": "Bob Remote",
                "icon": {"url": "https://remote.example/avatar.png"},
            }
        )
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None
        FediFollowing.objects.create(
            actor=self.user.fediactor,
            remote_actor_id=self.remote_actor,
            state=FediFollowing.ACCEPTED,
        )
        note_obj = {
            "id": "https://remote.example/notes/1",
            "type": "Note",
            "content": "<p>hello</p>",
            "inReplyTo": "https://example.com/notes/local1",
        }
        create = {
            "id": "https://remote.example/activities/2",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        self.assertFalse(FediRemoteActivity.objects.exists())

    @patch("fedi.utils.requests.get")
    def test_receive_like_and_undo(self, mock_get):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        note_uuid = uuid.uuid4()
        note_id = f"https://example.com/notes/{note_uuid}"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id=f"https://example.com/activities/{note_uuid}",
            type="Create",
            payload={"object": {"id": note_id, "type": "Note"}},
            visibility="public",
        )

        like = {
            "id": "https://remote.example/activities/like1",
            "type": "Like",
            "actor": self.remote_actor,
            "object": note_id,
        }
        body = json.dumps(like).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediLike.objects.count(), 1)

        req = rf.get(
            f"/notes/{note_uuid}/likes", HTTP_ACCEPT="application/activity+json"
        )
        resp = note_likes(req, note_uuid)
        data = json.loads(resp.content)
        self.assertEqual(data["totalItems"], 1)
        self.assertEqual(data["items"][0]["id"], like["id"])

        undo = {
            "id": "https://remote.example/activities/undo-like1",
            "type": "Undo",
            "actor": self.remote_actor,
            "object": {"id": like["id"], "type": "Like"},
        }
        body = json.dumps(undo).encode()
        headers = self._signed_headers(body)
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        self.assertFalse(FediLike.objects.exists())

    @patch("fedi.utils.requests.get")
    def test_receive_share_and_undo(self, mock_get):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        note_uuid = uuid.uuid4()
        note_id = f"https://example.com/notes/{note_uuid}"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id=f"https://example.com/activities/{note_uuid}",
            type="Create",
            payload={"object": {"id": note_id, "type": "Note"}},
            visibility="public",
        )

        announce = {
            "id": "https://remote.example/activities/share1",
            "type": "Announce",
            "actor": self.remote_actor,
            "object": note_id,
        }
        body = json.dumps(announce).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediShare.objects.count(), 1)

        req = rf.get(
            f"/notes/{note_uuid}/shares", HTTP_ACCEPT="application/activity+json"
        )
        resp = note_shares(req, note_uuid)
        data = json.loads(resp.content)
        self.assertEqual(data["totalItems"], 1)
        self.assertEqual(data["items"][0]["id"], announce["id"])

        undo = {
            "id": "https://remote.example/activities/undo-share1",
            "type": "Undo",
            "actor": self.remote_actor,
            "object": {"id": announce["id"], "type": "Announce"},
        }
        body = json.dumps(undo).encode()
        headers = self._signed_headers(body)
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        self.assertFalse(FediShare.objects.exists())

    @patch("fedi.utils.requests.get")
    def test_reply_update_bad_actor(self, mock_get):
        other_actor = "https://remote.example/users/charlie"
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        other_private_pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        other_public_pem = key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        other_actor_json = {
            "id": other_actor,
            "publicKey": {
                "id": f"{other_actor}#main-key",
                "owner": other_actor,
                "publicKeyPem": other_public_pem,
            },
        }

        def side_effect(url, *args, **kwargs):
            resp = Mock()
            if other_actor in url:
                resp.json.return_value = other_actor_json
            else:
                resp.json.return_value = self.actor_json
            resp.raise_for_status.return_value = None
            return resp

        mock_get.side_effect = side_effect

        parent_note_id = "https://example.com/notes/local1"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id = "https://remote.example/notes/reply1"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": parent_note_id,
            "content": "<p>Hello</p>",
            "published": "2025-01-01T12:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create1",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        inbox(request, "alice")
        reply = FediReply.objects.get()

        update = {
            "id": "https://remote.example/activities/update1",
            "type": "Update",
            "actor": other_actor,
            "object": {
                "id": note_id,
                "type": "Note",
                "inReplyTo": parent_note_id,
                "content": "<p>Edited</p>",
            },
        }
        body = json.dumps(update).encode()
        old_actor = self.remote_actor
        old_pem = self.remote_private_pem
        self.remote_actor = other_actor
        self.remote_private_pem = other_private_pem
        headers = self._signed_headers(body)
        self.remote_actor = old_actor
        self.remote_private_pem = old_pem
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply.refresh_from_db()
        self.assertEqual(reply.content_html, "<p>Hello</p>")
        self.assertEqual(reply.edit_count, 0)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertIn("reply.update.skipped.bad_actor", events)

    @patch("fedi.utils.requests.get")
    def test_reply_delete_bad_actor(self, mock_get):
        other_actor = "https://remote.example/users/charlie"
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        other_private_pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        other_public_pem = key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        other_actor_json = {
            "id": other_actor,
            "publicKey": {
                "id": f"{other_actor}#main-key",
                "owner": other_actor,
                "publicKeyPem": other_public_pem,
            },
        }

        def side_effect(url, *args, **kwargs):
            resp = Mock()
            if other_actor in url:
                resp.json.return_value = other_actor_json
            else:
                resp.json.return_value = self.actor_json
            resp.raise_for_status.return_value = None
            return resp

        mock_get.side_effect = side_effect

        parent_note_id = "https://example.com/notes/local1"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id = "https://remote.example/notes/reply1"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": parent_note_id,
            "content": "<p>Hello</p>",
            "published": "2025-01-01T12:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create1",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        inbox(request, "alice")
        reply = FediReply.objects.get()

        delete = {
            "id": "https://remote.example/activities/delete1",
            "type": "Delete",
            "actor": other_actor,
            "object": {"type": "Note", "id": note_id},
        }
        body = json.dumps(delete).encode()
        old_actor = self.remote_actor
        old_pem = self.remote_private_pem
        self.remote_actor = other_actor
        self.remote_private_pem = other_private_pem
        headers = self._signed_headers(body)
        self.remote_actor = old_actor
        self.remote_private_pem = old_pem
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply.refresh_from_db()
        self.assertIsNone(reply.deleted_at)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertIn("reply.delete.skipped.bad_actor", events)

    @patch("fedi.utils.requests.get")
    def test_reply_delete_scheme_mismatch(self, mock_get):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        parent_note_id = "https://example.com/notes/local1"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id_https = "https://remote.example/notes/reply1"
        note_obj = {
            "id": note_id_https,
            "type": "Note",
            "inReplyTo": parent_note_id,
            "content": "<p>Hello</p>",
            "published": "2025-01-01T12:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create1",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        inbox(request, "alice")
        reply = FediReply.objects.get()

        note_id_http = note_id_https.replace("https://", "http://")
        delete = {
            "id": "https://remote.example/activities/delete1",
            "type": "Delete",
            "actor": self.remote_actor,
            "object": {"type": "Tombstone", "id": note_id_http, "atomUri": note_id_http},
        }
        body = json.dumps(delete).encode()
        headers = self._signed_headers(body)
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply.refresh_from_db()
        self.assertIsNotNone(reply.deleted_at)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertIn("reply.deleted", events)

    @patch("fedi.utils.requests.get")
    def test_reply_delete_actor_scheme_mismatch(self, mock_get):
        remote_actor_http = self.remote_actor.replace("https://", "http://")
        actor_json_http = {
            "id": remote_actor_http,
            "inbox": f"{remote_actor_http}/inbox",
            "publicKey": {
                "id": f"{remote_actor_http}#main-key",
                "owner": remote_actor_http,
                "publicKeyPem": self.remote_public_pem,
            },
        }
        mock_get.return_value.json.return_value = actor_json_http
        mock_get.return_value.raise_for_status.return_value = None

        parent_note_id = "https://example.com/notes/local1"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id = "https://remote.example/notes/reply1"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": parent_note_id,
            "content": "<p>Hello</p>",
            "published": "2025-01-01T12:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create1",
            "type": "Create",
            "actor": remote_actor_http,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        old_actor = self.remote_actor
        self.remote_actor = remote_actor_http
        headers = self._signed_headers(body)
        self.remote_actor = old_actor
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        inbox(request, "alice")
        reply = FediReply.objects.get()

        mock_get.return_value.json.return_value = self.actor_json
        delete = {
            "id": "https://remote.example/activities/delete1",
            "type": "Delete",
            "actor": old_actor,
            "object": {"type": "Tombstone", "id": note_id, "atomUri": note_id},
        }
        body = json.dumps(delete).encode()
        headers = self._signed_headers(body)
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply.refresh_from_db()
        self.assertIsNotNone(reply.deleted_at)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertIn("reply.deleted", events)

    @patch("fedi.utils.requests.get")
    def test_reply_delete_not_found(self, mock_get):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        delete = {
            "id": "https://remote.example/activities/delete1",
            "type": "Delete",
            "actor": self.remote_actor,
            "object": "https://remote.example/notes/missing",
        }
        body = json.dumps(delete).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertIn("reply.delete.skipped.not_found", events)

    @patch("fedi.utils.requests.get")
    def test_reply_undo_create(self, mock_get):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        parent_note_id = "https://example.com/notes/local1"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id = "https://remote.example/notes/reply1"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": parent_note_id,
            "content": "<p>Hello</p>",
            "published": "2025-01-01T12:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create1",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        inbox(request, "alice")
        reply = FediReply.objects.get()

        undo = {
            "id": "https://remote.example/activities/undo1",
            "type": "Undo",
            "actor": self.remote_actor,
            "object": {
                "type": "Create",
                "object": {"id": note_id, "type": "Note"},
            },
        }
        body = json.dumps(undo).encode()
        headers = self._signed_headers(body)
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply.refresh_from_db()
        self.assertIsNotNone(reply.deleted_at)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertIn("reply.deleted.undo_create", events)

    @patch("fedi.utils.requests.get")
    def test_reply_undo_create_bad_actor(self, mock_get):
        other_actor = "https://remote.example/users/charlie"
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        other_private_pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        other_public_pem = key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        other_actor_json = {
            "id": other_actor,
            "publicKey": {
                "id": f"{other_actor}#main-key",
                "owner": other_actor,
                "publicKeyPem": other_public_pem,
            },
        }

        def side_effect(url, *args, **kwargs):
            resp = Mock()
            if other_actor in url:
                resp.json.return_value = other_actor_json
            else:
                resp.json.return_value = self.actor_json
            resp.raise_for_status.return_value = None
            return resp

        mock_get.side_effect = side_effect

        parent_note_id = "https://example.com/notes/local1"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id = "https://remote.example/notes/reply1"
        note_obj = {
            "id": note_id,
            "type": "Note",
            "inReplyTo": parent_note_id,
            "content": "<p>Hello</p>",
            "published": "2025-01-01T12:00:00Z",
        }
        create = {
            "id": "https://remote.example/activities/create1",
            "type": "Create",
            "actor": self.remote_actor,
            "object": note_obj,
        }
        body = json.dumps(create).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        inbox(request, "alice")
        reply = FediReply.objects.get()

        undo = {
            "id": "https://remote.example/activities/undo1",
            "type": "Undo",
            "actor": other_actor,
            "object": {
                "type": "Create",
                "object": {"id": note_id, "type": "Note"},
            },
        }
        body = json.dumps(undo).encode()
        old_actor = self.remote_actor
        old_pem = self.remote_private_pem
        self.remote_actor = other_actor
        self.remote_private_pem = other_private_pem
        headers = self._signed_headers(body)
        self.remote_actor = old_actor
        self.remote_private_pem = old_pem
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply.refresh_from_db()
        self.assertIsNone(reply.deleted_at)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertIn("reply.undo.skipped.bad_actor", events)

    @patch("fedi.utils.requests.get")
    def test_reply_update_upsert_before_create(self, mock_get):
        mock_get.return_value.json.return_value = self.actor_json
        mock_get.return_value.raise_for_status.return_value = None

        parent_note_id = "https://example.com/notes/local1"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/local1",
            type="Create",
            payload={"object": {"id": parent_note_id, "type": "Note"}},
            visibility="public",
        )

        note_id = "https://remote.example/notes/reply1"
        update = {
            "id": "https://remote.example/activities/update1",
            "type": "Update",
            "actor": self.remote_actor,
            "object": {
                "id": note_id,
                "type": "Note",
                "inReplyTo": parent_note_id,
                "content": "<p>Hello<script>alert(1)</script></p>",
            },
        }
        body = json.dumps(update).encode()
        headers = self._signed_headers(body)
        rf = RequestFactory()
        request = rf.post(
            "/users/alice/inbox", body, content_type="application/activity+json"
        )
        request.META.update(headers)
        with self.assertLogs("fedi", level="INFO") as cm:
            response = inbox(request, "alice")
        self.assertEqual(response.status_code, 202)
        reply = FediReply.objects.get()
        self.assertEqual(reply.ap_id, note_id)
        self.assertEqual(reply.edit_count, 1)
        self.assertNotIn("<script>", reply.content_html)
        formatter = FediJsonFormatter()
        logs = [json.loads(formatter.format(r)) for r in cm.records]
        events = {e["evt"]: e for e in logs}
        self.assertIn("reply.updated", events)

