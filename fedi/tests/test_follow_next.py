"""Without JavaScript, a follow must return the reader where they came from."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediRemoteActor

REMOTE_ID = "https://remote.example/users/charlie"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FollowNextTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.alice = User.objects.create_user(username="alice", password="pwd")
        profile = self.alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        FediRemoteActor.objects.create(
            id=REMOTE_ID, username="charlie", host="remote.example"
        )
        self.client.force_login(self.alice)
        self.url = reverse("follow_remote", args=["remote.example", "charlie"])
        self.here = reverse("following", args=["alice"])

    def test_a_follow_returns_to_the_page_it_was_made_from(self):
        with patch("fedi.tasks.send_follow.delay"):
            resp = self.client.post(self.url, {"next": self.here})
        self.assertRedirects(resp, self.here, fetch_redirect_response=False)

    def test_a_follow_ignores_a_next_pointing_off_site(self):
        with patch("fedi.tasks.send_follow.delay"):
            resp = self.client.post(self.url, {"next": "https://evil.example/steal"})
        self.assertRedirects(
            resp,
            reverse("remote_profile", args=["remote.example", "charlie"]),
            fetch_redirect_response=False,
        )
