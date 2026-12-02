"""The follow button must say where a request stands, without a page reload."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediFollowing, FediRemoteActor

REMOTE_ID = "https://remote.example/users/charlie"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FollowRequestTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.alice = User.objects.create_user(username="alice", password="pwd")
        profile = cls.alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.alice.fediactor
        FediRemoteActor.objects.create(id=REMOTE_ID, username="charlie", host="remote.example")
        cls.follow_url = reverse("follow_remote", args=["remote.example", "charlie"])
        cls.state_url = reverse("follow_state_remote", args=["remote.example", "charlie"])

    def setUp(self):
        self.client.force_login(self.alice)

    def _follow(self, **kwargs):
        return self.client.post(self.follow_url, **kwargs)

    def test_follow_records_the_request_without_waiting_on_the_remote_server(self):
        with patch("fedi.tasks.send_follow.delay") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self._follow()
        following = FediFollowing.objects.get(actor=self.actor, remote_actor_id=REMOTE_ID)
        self.assertEqual(following.state, FediFollowing.PENDING)
        self.assertTrue(following.follow_ap_id)
        queued.assert_called_once_with(following.id)

    def test_follow_resolves_a_known_actor_without_webfinger(self):
        with patch("fedi.views.discover_actor") as discover, patch("fedi.tasks.send_follow.delay"):
            self._follow()
        discover.assert_not_called()

    def test_follow_explains_itself_when_javascript_is_off(self):
        with patch("fedi.tasks.send_follow.delay"):
            resp = self._follow()
        self.assertEqual(resp.status_code, 302)
        notices = [str(m) for m in get_messages(resp.wsgi_request)]
        self.assertIn("Follow request sent to @charlie@remote.example.", notices)

    def test_follow_swaps_the_button_in_place_for_htmx(self):
        with patch("fedi.tasks.send_follow.delay"):
            resp = self._follow(headers={"hx-request": "true"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Follow requested")
        self.assertNotContains(resp, "<html")

    def test_pending_button_refreshes_itself_then_settles(self):
        following = FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=REMOTE_ID,
            state=FediFollowing.PENDING,
            follow_ap_id="https://example.com/follows/1",
        )
        resp = self.client.get(self.state_url)
        self.assertContains(resp, "Follow requested")
        self.assertContains(resp, "hx-get")

        FediFollowing.objects.filter(pk=following.pk).update(
            created_at=timezone.now() - timedelta(minutes=10)
        )
        resp = self.client.get(self.state_url)
        self.assertContains(resp, "Follow requested")
        self.assertNotContains(resp, "hx-get")

    def test_accepted_request_turns_the_button_into_following(self):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=REMOTE_ID,
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/follows/1",
        )
        resp = self.client.get(self.state_url)
        self.assertContains(resp, "Following")
        self.assertContains(resp, "Unfollow")
        self.assertNotContains(resp, "hx-get")

    def pending_with(self, last_error):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=REMOTE_ID,
            state=FediFollowing.PENDING,
            follow_ap_id="https://example.com/follows/1",
            last_error=last_error,
        )
        return self.client.get(self.state_url)

    def test_a_failed_delivery_is_reported_on_the_pending_button(self):
        resp = self.pending_with(FediFollowing.SERVER_REFUSED)

        self.assertContains(resp, "Their server would not take the request.")
        self.assertContains(resp, "still being tried")

    def test_a_request_nobody_is_still_trying_does_not_promise_a_retry(self):
        resp = self.pending_with(f"{FediFollowing.GAVE_UP}{FediFollowing.NO_SUCH_ACCOUNT}")

        self.assertContains(resp, "There is no account by that name.")
        self.assertNotContains(resp, "still being tried")
        self.assertContains(resp, "no longer being tried")

    def test_a_reason_written_before_there_was_a_vocabulary_says_nothing(self):
        resp = self.pending_with("actor unreachable: status 301")

        self.assertNotContains(resp, "301")
        self.assertContains(resp, "Follow requested")
        # The hourglass says it waits: no line under it, but for an account that approves.
        self.assertNotContains(resp, "Waiting for an answer")
        FediRemoteActor.objects.filter(id=REMOTE_ID).update(approves_followers=True)
        self.assertContains(self.client.get(self.state_url), "approves its followers")

    def test_withdrawing_a_pending_request_says_so(self):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=REMOTE_ID,
            state=FediFollowing.PENDING,
            follow_ap_id="https://example.com/follows/1",
        )
        with patch("fedi.tasks.send_undo_follow.delay"):
            resp = self.client.post(reverse("unfollow_remote", args=["remote.example", "charlie"]))
        notices = [str(m) for m in get_messages(resp.wsgi_request)]
        self.assertIn("Follow request to @charlie@remote.example withdrawn.", notices)
        self.assertFalse(
            FediFollowing.objects.filter(actor=self.actor, remote_actor_id=REMOTE_ID).exists()
        )
