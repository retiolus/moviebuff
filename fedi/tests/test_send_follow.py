"""The Follow leaves the request cycle, so the task owns delivery and retries."""

from types import SimpleNamespace
from unittest.mock import patch

from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.models import FediFollowing, FediRemoteActor
from fedi.tasks import send_follow
from fedi.utils import HttpSignatureError

REMOTE_ID = "https://remote.example/users/charlie"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SendFollowTaskTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.alice = User.objects.create_user(username="alice", password="pwd")
        cls.actor = cls.alice.fediactor
        cls.following = FediFollowing.objects.create(
            actor=cls.actor,
            remote_actor_id=REMOTE_ID,
            state=FediFollowing.PENDING,
            follow_ap_id="https://example.com/users/alice/follows/abc",
        )

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_it_delivers_the_recorded_follow_id(self, mock_fetch, mock_post):
        mock_fetch.return_value = {"inbox": "https://remote.example/inbox"}
        mock_post.return_value = SimpleNamespace(status_code=202)

        self.assertTrue(send_follow(self.following.id))

        target, payload = mock_post.call_args.args[1], mock_post.call_args.args[2]
        self.assertEqual(target, "https://remote.example/inbox")
        self.assertEqual(payload["type"], "Follow")
        self.assertEqual(payload["id"], self.following.follow_ap_id)
        self.assertEqual(payload["object"], REMOTE_ID)

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_the_account_followed_is_one_this_server_knows(self, mock_fetch, mock_post):
        mock_fetch.return_value = {
            "id": REMOTE_ID,
            "preferredUsername": "charlie",
            "inbox": "https://remote.example/inbox",
        }
        mock_post.return_value = SimpleNamespace(status_code=202)

        send_follow(self.following.id)

        self.assertEqual(FediRemoteActor.objects.get(id=REMOTE_ID).username, "charlie")

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_it_prefers_the_personal_inbox_over_the_shared_one(self, mock_fetch, mock_post):
        mock_fetch.return_value = {
            "inbox": "https://remote.example/users/charlie/inbox",
            "endpoints": {"sharedInbox": "https://remote.example/inbox"},
        }
        mock_post.return_value = SimpleNamespace(status_code=202)

        send_follow(self.following.id)

        self.assertEqual(mock_post.call_args.args[1], "https://remote.example/users/charlie/inbox")

    @patch("fedi.tasks.fetch_actor")
    def test_a_server_that_says_nothing_is_asked_again(self, mock_fetch):
        mock_fetch.side_effect = HttpSignatureError("connection refused", temporary=True)

        with self.assertRaises(Retry):
            send_follow(self.following.id)

        self.following.refresh_from_db()
        self.assertEqual(self.following.last_error, FediFollowing.SERVER_SILENT)
        self.assertEqual(self.following.state, FediFollowing.PENDING)

    @patch("fedi.tasks.fetch_actor")
    def test_a_server_with_nobody_by_that_name_is_not_asked_again(self, mock_fetch):
        # It has been asked and has answered: eight more tries over the next hours are the same
        # answer.
        mock_fetch.side_effect = HttpSignatureError("no such actor", status=404)

        self.assertFalse(send_follow(self.following.id))

        self.following.refresh_from_db()
        self.assertEqual(
            self.following.last_error,
            f"{FediFollowing.GAVE_UP}{FediFollowing.NO_SUCH_ACCOUNT}",
        )

    @patch("fedi.tasks.fetch_actor")
    def test_a_server_answering_something_unusable_is_asked_again(self, mock_fetch):
        mock_fetch.side_effect = HttpSignatureError("unreadable actor", status=500, temporary=True)

        with self.assertRaises(Retry):
            send_follow(self.following.id)

        self.following.refresh_from_db()
        self.assertEqual(self.following.last_error, FediFollowing.SERVER_REFUSED)

    @patch("fedi.tasks.fetch_actor")
    def test_a_server_refusing_the_account_for_good_is_not_asked_again(self, mock_fetch):
        mock_fetch.side_effect = HttpSignatureError("forbidden", status=403)

        self.assertFalse(send_follow(self.following.id))

        self.following.refresh_from_db()
        self.assertEqual(
            self.following.last_error, f"{FediFollowing.GAVE_UP}{FediFollowing.SERVER_REFUSED}"
        )

    @patch("fedi.tasks.fetch_actor")
    def test_an_account_that_cannot_be_read_for_good_is_not_asked_again(self, mock_fetch):
        # Refused to fetch, or a document that is no actor: neither says to come back later.
        for status, trouble in (
            (None, FediFollowing.SERVER_SILENT),
            (200, FediFollowing.SERVER_REFUSED),
        ):
            with self.subTest(status=status):
                mock_fetch.side_effect = HttpSignatureError("not an actor", status=status)

                self.assertFalse(send_follow(self.following.id))

                self.following.refresh_from_db()
                self.assertEqual(self.following.last_error, f"{FediFollowing.GAVE_UP}{trouble}")

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_a_follow_refused_for_good_is_not_sent_again(self, mock_fetch, mock_post):
        mock_fetch.return_value = {"inbox": "https://remote.example/inbox"}
        for status, last_error in (
            (403, f"{FediFollowing.GAVE_UP}{FediFollowing.SERVER_REFUSED}"),
            (503, FediFollowing.SERVER_REFUSED),
        ):
            with self.subTest(status=status):
                mock_post.return_value = SimpleNamespace(status_code=status)
                try:
                    send_follow(self.following.id)
                    retried = False
                except Retry:
                    retried = True

                self.following.refresh_from_db()
                self.assertEqual(self.following.last_error, last_error)
                self.assertEqual(retried, status == 503)

    @patch("fedi.tasks.fetch_actor")
    def test_nothing_of_the_exception_reaches_the_row(self, mock_fetch):
        # What is stored goes on the page: an address and a status code are not something a reader
        # can act on or read in their language.
        mock_fetch.side_effect = HttpSignatureError(
            "Error fetching actor https://peer.example/users/x: no answer", temporary=True
        )

        with self.assertRaises(Retry):
            send_follow(self.following.id)

        self.following.refresh_from_db()
        self.assertNotIn("http", self.following.last_error)
        self.assertNotIn("301", self.following.last_error)

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_it_stops_when_the_request_was_withdrawn(self, mock_fetch, mock_post):
        following_id = self.following.id
        self.following.delete()

        self.assertFalse(send_follow(following_id))
        mock_post.assert_not_called()

    @patch("fedi.tasks.post_activity")
    @patch("fedi.tasks.fetch_actor")
    def test_it_stops_when_the_request_was_already_accepted(self, mock_fetch, mock_post):
        self.following.state = FediFollowing.ACCEPTED
        self.following.save(update_fields=["state"])

        self.assertFalse(send_follow(self.following.id))
        mock_post.assert_not_called()
