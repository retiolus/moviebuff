"""A shelf shown as its titles, or as the entries it was built from."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from movies.models import Movie, Watched, Watchlist
from tv.models import TvProgress, TvShow


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ShelfViewSwitchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.movie = Movie.objects.create(title="Zodiac", tmdb_poster_path="/z.jpg")
        Watched.objects.create(user=cls.user, movie=cls.movie, watched_date=timezone.now())

    def page(self, query):
        return self.client.get(reverse("actor", args=["alice"]) + f"?{query}").content.decode()

    def test_a_shelf_opens_on_its_posters(self):
        body = self.page("tab=watched")

        self.assertIn(f'data-item-key="movie-{self.movie.id}"', body)
        self.assertIn("view=activity", body)

    def test_asking_for_the_activity_shows_the_entries_instead_of_the_posters(self):
        body = self.page("tab=watched&view=activity")

        self.assertNotIn(f'data-item-key="movie-{self.movie.id}"', body)
        self.assertIn('role="feed"', body)

    def test_the_activity_view_offers_the_way_back_to_the_posters(self):
        body = self.page("tab=watched&view=activity")

        # The tab strip links to the shelf too, so the switch itself is looked for.
        self.assertIn("shelf-bar-views", body)
        self.assertIn('href="?tab=watched"', body)

    def test_the_activity_view_leaves_out_the_orderings_that_do_not_apply(self):
        body = self.page("tab=watched&view=activity")

        self.assertNotIn('name="sort"', body)

    def test_a_view_nobody_minted_is_answered_with_the_posters(self):
        body = self.page("tab=watched&view=carousel")

        self.assertIn(f'data-item-key="movie-{self.movie.id}"', body)

    def test_another_member_s_shelf_badges_what_the_reader_watched_or_wants(self):
        wanted, unseen = (Movie.objects.create(title=title) for title in ("Alien", "Up"))
        for movie in (wanted, unseen):
            Watched.objects.create(user=self.user, movie=movie, watched_date=timezone.now())
        reader = get_user_model().objects.create_user(username="bob", password="pwd")
        Watched.objects.create(user=reader, movie=self.movie, watched_date=timezone.now())
        Watchlist.objects.create(user=reader, movie=wanted)
        self.client.force_login(reader)

        body = self.page("tab=watched")

        for movie, badge in ((self.movie, "state-watched"), (wanted, "state-watchlist")):
            card = body.split(f'data-item-key="movie-{movie.id}"', 1)[1].split("data-item-key")[0]
            self.assertIn(f"state-badge {badge}", card)
        self.assertEqual(body.count('class="state-badge '), 2)

    def test_the_owner_s_own_shelf_wears_no_badge(self):
        self.client.force_login(self.user)

        self.assertNotIn("state-badge state-watched", self.page("tab=watched"))


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ShelfActivityTests(TestCase):
    """The entries shown are the ones that put something on the shelf being read."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor

    def setUp(self):
        self.note("watched a film", "watched")
        self.note("wished for a film", "watchlist")

    def note(self, content, action):
        note_id = f"https://example.com/notes/{content.replace(' ', '-')}"
        return FediActivity.objects.create(
            actor=self.actor,
            ap_id=f"{note_id}/act",
            type="Create",
            visibility="public",
            payload={
                "type": "Create",
                "object": {
                    "id": note_id,
                    "type": "Note",
                    "content": content,
                    "movieAction": action,
                },
            },
        )

    def entries_on(self, shelf):
        return self.client.get(
            reverse("actor", args=["alice"]) + f"?tab={shelf}&view=activity"
        ).content.decode()

    def test_an_entry_is_stored_knowing_which_shelf_it_fills(self):
        self.assertEqual(
            sorted(FediActivity.objects.values_list("action", flat=True)),
            ["watched", "watchlist"],
        )

    def test_the_watched_shelf_shows_only_what_was_watched(self):
        body = self.entries_on("watched")

        self.assertIn("watched a film", body)
        self.assertNotIn("wished for a film", body)

    def test_the_watchlist_shows_only_what_was_wished_for(self):
        body = self.entries_on("watchlist")

        self.assertIn("wished for a film", body)
        self.assertNotIn("watched a film", body)

    def test_a_shelf_nobody_has_said_anything_about_says_so(self):
        show = TvShow.objects.create(tmdb_id=1, title="Quiet", tmdb_poster_path="/q.jpg")
        # A show sits on the progress axis: this is a shelf with nothing said, not an empty shelf.
        TvProgress.objects.create(user=self.user, show=show, state=TvProgress.WATCHED)
        FediActivity.objects.all().delete()

        self.assertIn("Nothing said about this shelf yet.", self.entries_on("watched"))
