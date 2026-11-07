from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediRemoteActivity, FediRemoteActor, FediReply
from fedi.tests.fakes import resolving_publicly
from fedi.utils import checked_addresses
from movies.models import Movie, MovieAlias

ACTOR_ID = "https://remote.example/actors/bob"


def discovered(**extra):
    """What WebFinger and the actor document hand back for an unknown account."""
    data = {"id": ACTOR_ID, "preferredUsername": "bob", "name": "Bobby"}
    data.update(extra)
    icon = data.get("icon") or {}
    return ACTOR_ID, data, data["name"], icon.get("url", "")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class RemoteProfileViewTests(TestCase):
    def setUp(self):
        self.actor_id = ACTOR_ID
        # An account this server has already met: the page is rendered from
        # what was stored the first time, which is the ordinary case.
        self.remote_actor = FediRemoteActor.objects.create(
            id=self.actor_id,
            username="bob",
            host="remote.example",
            display_name="Bobby",
            avatar_url="https://remote.example/bob.jpg",
            is_moviebuff=True,
            last_synced_at=timezone.now(),
        )
        # A shelf is a page of titles, so an entry has to be about one this server
        # holds — which is what ingestion guarantees before an entry is stored.
        self.seen = Movie.objects.create(
            tmdb_id=11, title="I watched this", tmdb_poster_path="/w.jpg"
        )
        self.wished = Movie.objects.create(
            tmdb_id=22, title="Added to watchlist", tmdb_poster_path="/l.jpg"
        )
        for idx, (content, movie) in enumerate(
            [("I watched this", self.seen), ("Added to watchlist", self.wished)]
        ):
            payload = {
                "@context": ["https://www.w3.org/ns/activitystreams"],
                "id": f"https://remote.example/act/{idx}",
                "type": "Create",
                "actor": self.actor_id,
                "object": {
                    "id": f"https://remote.example/note/{idx}",
                    "type": "Note",
                    "content": content,
                    "movie": {"tmdb_id": movie.tmdb_id},
                },
            }
            FediRemoteActivity.objects.create(
                remote_actor=self.remote_actor,
                ap_id=payload["id"],
                type="Create",
                payload=payload,
            )

    def test_a_host_that_holds_no_server_is_not_found_rather_than_an_error(self):
        self.assertEqual(checked_addresses("https://a]/users/bob"), [])
        self.assertEqual(checked_addresses("https://remote.example:port/users/bob"), [])

        page = self.client.get(reverse("remote_profile", args=["a]", "bob"]))

        self.assertLess(page.status_code, 500)

    def test_an_address_read_one_way_here_and_another_way_on_the_wire_reaches_nothing(self):
        with resolving_publicly():
            self.assertNotEqual(checked_addresses("https://fine.example/users/bob"), [])
            self.assertEqual(checked_addresses("https://bad.example\\@fine.example/users/bob"), [])

    def test_drawing_an_answer_pairs_no_address_with_a_film(self):
        godfather = "https://neodb.social/movie/the-godfather"
        FediReply.objects.create(
            ap_id="https://neodb.social/@bob@remote.example/posts/1/",
            parent_note_id="https://example.com/notes/1",
            author_actor_id=self.actor_id,
            published=timezone.now(),
            raw={
                "id": "https://neodb.social/@bob@remote.example/posts/1/",
                "type": "Note",
                "attributedTo": self.actor_id,
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
                "movie": {
                    "tmdb_id": self.seen.tmdb_id,
                    "external_resources": [{"url": "https://trakt.tv/movies/the-godfather"}],
                },
                "tag": [{"type": "Movie", "href": godfather, "name": "The Godfather"}],
            },
        )

        page = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))

        self.assertEqual(page.status_code, 200)
        self.assertFalse(MovieAlias.objects.filter(url=godfather).exists())
        self.assertFalse(self.seen.external_ids.exists())

    def test_remote_profile_tabs(self):
        url = reverse("remote_profile", args=["remote.example", "bob"])
        seen = reverse("movie_details", args=[self.seen.id])
        wished = reverse("movie_details", args=[self.wished.id])

        resp = self.client.get(url + "?tab=watched")
        self.assertContains(resp, seen)
        self.assertNotContains(resp, wished)
        resp = self.client.get(url + "?tab=watchlist")
        self.assertContains(resp, wished)
        self.assertNotContains(resp, seen)
        self.assertContains(resp, "Bobby")

    def test_a_peer_s_shelves_are_the_grid_a_member_s_own_shelves_are(self):
        resp = self.client.get(
            reverse("remote_profile", args=["remote.example", "bob"]) + "?tab=watched"
        )

        # The same include, so the same markup: one poster per title, and the
        # controls that read the shelf above them.
        self.assertContains(resp, f'data-item-key="movie-{self.seen.id}"')
        self.assertContains(resp, 'class="shelf-controls"')

    def test_a_peer_s_shelf_is_read_in_the_order_the_address_asks_for(self):
        resp = self.client.get(
            reverse("remote_profile", args=["remote.example", "bob"]) + "?tab=watched&sort=title"
        )

        self.assertEqual(resp.context["shelf"]["sort"], "title")

    @patch("fedi.views.discover_actor")
    def test_a_known_account_is_read_without_asking_its_server(self, mock_discover):
        # The page used to walk to the other server twice before it drew
        # anything — on every tab, every time. It is all in hand already.
        url = reverse("remote_profile", args=["remote.example", "bob"])
        for query in ("", "?tab=watched", "?tab=watchlist"):
            self.assertEqual(self.client.get(url + query).status_code, 200)
        mock_discover.assert_not_called()

    @patch("fedi.views.discover_actor")
    def test_a_handle_written_in_another_case_is_the_same_handle(self, mock_discover):
        resp = self.client.get(reverse("remote_profile", args=["Remote.Example", "Bob"]))
        self.assertEqual(resp.status_code, 200)
        mock_discover.assert_not_called()

    @patch("fedi.views.discover_actor")
    def test_an_account_never_seen_before_is_discovered_once(self, mock_discover):
        FediRemoteActivity.objects.all().delete()
        FediRemoteActor.objects.all().delete()
        mock_discover.return_value = discovered(
            summary="<p>Movie critic</p>",
            url="https://remote.example/@bob",
            icon={"url": "https://remote.example/bob.jpg"},
        )
        url = reverse("remote_profile", args=["remote.example", "bob"])
        with patch("fedi.views._queue"):
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(mock_discover.call_count, 1)
        stored = FediRemoteActor.objects.get(id=self.actor_id)
        self.assertEqual(stored.display_name, "Bobby")
        self.assertEqual(stored.avatar_url, "https://remote.example/bob.jpg")
        self.assertEqual(stored.profile_url, "https://remote.example/@bob")

    def test_remote_profile_renders_movie_activity(self):
        Movie.objects.create(
            tmdb_id=1,
            title="The Movie",
            overview="Test",
            release_date="2020-01-01",
            tmdb_poster_path="https://img.example/movie.jpg",
        )
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://remote.example/act/99",
            "type": "Create",
            "actor": self.actor_id,
            "object": {
                "id": "https://remote.example/note/99",
                "type": "Note",
                "content": "Watched The Movie",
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
        url = reverse("remote_profile", args=["remote.example", "bob"])
        resp = self.client.get(url)
        self.assertContains(resp, "Rated 4.0 out of 5")
        self.assertContains(resp, "Great!")

    def test_remote_profile_follow_button_enabled(self):
        User = get_user_model()
        User.objects.create_user(username="alice", password="pwd")
        self.client.login(username="alice", password="pwd")
        url = reverse("remote_profile", args=["remote.example", "bob"])
        resp = self.client.get(url)
        self.assertContains(resp, "btn btn-primary")
        self.assertNotContains(resp, "does not run MovieBuff")

    def test_a_non_moviebuff_account_is_still_followable(self):
        FediRemoteActor.objects.filter(pk=self.remote_actor.pk).update(
            is_moviebuff=False,
            summary="<p>Movie critic</p>",
            profile_url="https://remote.example/@bob",
        )
        User = get_user_model()
        User.objects.create_user(username="alice", password="pwd")
        self.client.login(username="alice", password="pwd")
        url = reverse("remote_profile", args=["remote.example", "bob"])
        resp = self.client.get(url)
        # The button stays live: a Follow is plain ActivityPub, not a MovieBuff
        # extension. Below it, what the account said here about a film still
        # shows — these posts each name one — without the shelves a MovieBuff
        # account has.
        self.assertContains(resp, "btn btn-primary")
        self.assertContains(resp, "does not run MovieBuff")
        self.assertContains(resp, "Movie critic")
        self.assertContains(resp, "https://remote.example/@bob")
        self.assertContains(resp, "I watched this")
        self.assertNotContains(resp, 'href="?tab=watched"')

    @patch("fedi.views.discover_actor")
    def test_a_remote_bio_is_sanitized_before_it_is_stored(self, mock_discover):
        FediRemoteActivity.objects.all().delete()
        FediRemoteActor.objects.all().delete()
        mock_discover.return_value = discovered(summary="<p>Hi<script>alert(1)</script></p>")
        with patch("fedi.views._queue"):
            resp = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))
        stored = FediRemoteActor.objects.get(id=self.actor_id)
        self.assertNotIn("<script>", stored.summary)
        self.assertNotContains(resp, "<script>alert(1)</script>")

    def test_the_tabs_count_what_they_hold(self):
        resp = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))
        self.assertEqual(resp.context["counts"]["activity"], 2)
        self.assertEqual(resp.context["counts"]["watched"], 1)
        self.assertEqual(resp.context["counts"]["watchlist"], 1)

    def test_a_profile_never_synced_asks_for_a_backfill(self):
        FediRemoteActivity.objects.all().delete()
        FediRemoteActor.objects.filter(pk=self.remote_actor.pk).update(last_synced_at=None)
        with patch("fedi.views._queue") as queued:
            resp = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))
        self.assertTrue(resp.context["never_synced"])
        self.assertContains(resp, "Fetching this account")
        self.assertEqual(queued.call_args.args[1], self.actor_id)

    @override_settings(FEDI_DISCOVER_RATELIMIT=1)
    @patch("fedi.views.discover_actor")
    def test_a_visitor_not_signed_in_discovers_accounts_within_a_budget(self, mock_discover):
        FediRemoteActivity.objects.all().delete()
        FediRemoteActor.objects.all().delete()
        mock_discover.side_effect = [
            discovered(),
            ("https://remote.example/actors/carol", {"id": "x"}, "Carol", ""),
        ]

        with patch("fedi.views._queue") as queued:
            first = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))
            second = self.client.get(reverse("remote_profile", args=["remote.example", "carol"]))

        self.assertEqual((first.status_code, second.status_code), (200, 429))
        self.assertContains(second, "try again in an hour", status_code=429)
        self.assertEqual(mock_discover.call_count, 1)
        self.assertEqual(queued.call_count, 1)

    @override_settings(FEDI_DISCOVER_RATELIMIT=0)
    def test_a_visitor_not_signed_in_past_the_budget_has_no_outbox_walked(self):
        FediRemoteActor.objects.filter(pk=self.remote_actor.pk).update(last_synced_at=None)

        with patch("fedi.views._queue") as queued:
            page = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))

        self.assertEqual(page.status_code, 200)
        queued.assert_not_called()

    @override_settings(FEDI_DISCOVER_RATELIMIT=0)
    def test_a_member_has_an_outbox_walked_whatever_the_budget(self):
        FediRemoteActor.objects.filter(pk=self.remote_actor.pk).update(last_synced_at=None)
        self.client.force_login(get_user_model().objects.create_user(username="alice"))

        with patch("fedi.views._queue") as queued:
            self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))

        self.assertEqual(queued.call_args.args[1], self.actor_id)
