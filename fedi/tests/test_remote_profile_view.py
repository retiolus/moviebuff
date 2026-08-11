from django.test import TestCase, override_settings
from unittest.mock import patch
from django.urls import reverse
from django.contrib.auth import get_user_model
from fedi.models import FediRemoteActor, FediRemoteActivity
from movies.models import Movie

@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class RemoteProfileViewTests(TestCase):
    def setUp(self):
        self.actor_id = "https://remote.example/actors/bob"
        self.remote_actor = FediRemoteActor.objects.create(
            id=self.actor_id, username="bob", host="remote.example"
        )
        for idx, content in enumerate(["I watched this", "Added to watchlist"]):
            payload = {
                "@context": ["https://www.w3.org/ns/activitystreams"],
                "id": f"https://remote.example/act/{idx}",
                "type": "Create",
                "actor": self.actor_id,
                "object": {
                    "id": f"https://remote.example/note/{idx}",
                    "type": "Note",
                    "content": content,
                },
            }
            FediRemoteActivity.objects.create(
                remote_actor=self.remote_actor,
                ap_id=payload["id"],
                type="Create",
                payload=payload,
            )

    @patch("fedi.views.is_moviebuff_actor", return_value=True)
    @patch("fedi.views.discover_actor")
    def test_remote_profile_tabs(self, mock_discover, mock_mb):
        mock_discover.return_value = (
            self.actor_id,
            {
                "id": self.actor_id,
                "preferredUsername": "bob",
                "name": "Bobby",
                "icon": {"url": "https://remote.example/bob.jpg"},
            },
            "Bobby",
            "https://remote.example/bob.jpg",
        )
        url = reverse("remote_profile", args=["remote.example", "bob"])
        resp = self.client.get(url + "?tab=watched")
        self.assertContains(resp, "I watched this")
        self.assertNotContains(resp, "Added to watchlist")
        resp = self.client.get(url + "?tab=watchlist")
        self.assertContains(resp, "Added to watchlist")
        self.assertNotContains(resp, "I watched this")
        self.remote_actor.refresh_from_db()
        self.assertEqual(self.remote_actor.display_name, "Bobby")
        self.assertEqual(self.remote_actor.avatar_url, "https://remote.example/bob.jpg")

    @patch("fedi.views.is_moviebuff_actor", return_value=True)
    @patch("fedi.views.discover_actor")
    def test_remote_profile_renders_movie_activity(self, mock_discover, mock_mb):
        Movie.objects.create(
            tmdb_id=1,
            title="The Film",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/film.jpg",
        )
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://remote.example/act/99",
            "type": "Create",
            "actor": self.actor_id,
            "object": {
                "id": "https://remote.example/note/99",
                "type": "Note",
                "content": "Watched The Film",
                "movie": {"tmdb_id": 1},
                "rating": 4,
                "review": "Great!",
            },
        }
        FediRemoteActivity.objects.create(
            remote_actor=self.remote_actor,
            ap_id=payload["id"],
            type="Create",
            payload=payload,
        )
        mock_discover.return_value = (
            self.actor_id,
            {
                "id": self.actor_id,
                "preferredUsername": "bob",
                "name": "Bobby",
                "icon": {"url": "https://remote.example/bob.jpg"},
            },
            "Bobby",
            "https://remote.example/bob.jpg",
        )
        url = reverse("remote_profile", args=["remote.example", "bob"])
        resp = self.client.get(url)
        self.assertContains(resp, "Rated 4.0 out of 5")
        self.assertContains(resp, "Great!")

    @patch("fedi.views.is_moviebuff_actor", return_value=True)
    @patch("fedi.views.discover_actor")
    def test_remote_profile_follow_button_enabled(self, mock_discover, mock_mb):
        User = get_user_model()
        User.objects.create_user(username="alice", password="pwd")
        self.client.login(username="alice", password="pwd")
        mock_discover.return_value = (
            self.actor_id,
            {"id": self.actor_id, "preferredUsername": "bob"},
            "bob",
            "",
        )
        url = reverse("remote_profile", args=["remote.example", "bob"])
        resp = self.client.get(url)
        self.assertContains(resp, "btn btn-primary")
        self.assertNotContains(resp, "does not run MovieBuff")

    @patch("fedi.views.is_moviebuff_actor", return_value=False)
    @patch("fedi.views.discover_actor")
    def test_a_non_moviebuff_account_is_still_followable(self, mock_discover, mock_mb):
        User = get_user_model()
        User.objects.create_user(username="alice", password="pwd")
        self.client.login(username="alice", password="pwd")
        mock_discover.return_value = (
            self.actor_id,
            {
                "id": self.actor_id,
                "preferredUsername": "bob",
                "summary": "<p>Film critic</p>",
                "url": "https://remote.example/@bob",
            },
            "bob",
            "",
        )
        url = reverse("remote_profile", args=["remote.example", "bob"])
        resp = self.client.get(url)
        # The button stays live: a Follow is plain ActivityPub, not a MovieBuff
        # extension. Only the posts below it are out of reach.
        self.assertContains(resp, "btn btn-primary")
        self.assertContains(resp, "does not run MovieBuff")
        self.assertContains(resp, "Film critic")
        self.assertContains(resp, "https://remote.example/@bob")
        self.assertNotContains(resp, "I watched this")

    @patch("fedi.views.is_moviebuff_actor", return_value=False)
    @patch("fedi.views.discover_actor")
    def test_a_remote_bio_is_sanitized_before_it_is_stored(
        self, mock_discover, mock_mb
    ):
        mock_discover.return_value = (
            self.actor_id,
            {
                "id": self.actor_id,
                "preferredUsername": "bob",
                "summary": '<p>Hi<script>alert(1)</script></p>',
            },
            "bob",
            "",
        )
        resp = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))
        self.remote_actor.refresh_from_db()
        self.assertNotIn("<script>", self.remote_actor.summary)
        self.assertNotContains(resp, "<script>alert(1)</script>")

    @patch("fedi.views.is_moviebuff_actor", return_value=True)
    @patch("fedi.views.discover_actor")
    def test_the_tabs_count_what_they_hold(self, mock_discover, mock_mb):
        mock_discover.return_value = (
            self.actor_id,
            {"id": self.actor_id, "preferredUsername": "bob"},
            "bob",
            "",
        )
        with patch("fedi.views._queue"):
            resp = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))
        self.assertEqual(resp.context["counts"]["activity"], 2)
        self.assertEqual(resp.context["counts"]["watched"], 1)
        self.assertEqual(resp.context["counts"]["watchlist"], 1)

    @patch("fedi.views.is_moviebuff_actor", return_value=True)
    @patch("fedi.views.discover_actor")
    def test_a_profile_never_synced_asks_for_a_backfill(self, mock_discover, mock_mb):
        FediRemoteActivity.objects.all().delete()
        mock_discover.return_value = (
            self.actor_id,
            {"id": self.actor_id, "preferredUsername": "bob"},
            "bob",
            "",
        )
        with patch("fedi.views._queue") as queued:
            resp = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))
        self.assertTrue(resp.context["never_synced"])
        self.assertContains(resp, "Fetching this account")
        self.assertEqual(queued.call_args.args[1], self.actor_id)
