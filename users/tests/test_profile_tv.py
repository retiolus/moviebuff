"""A member's page holds their films and their shows on the same shelves."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, Watched, Watchlist
from tv.models import TvProgress, TvShow, TvWatchlist


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ProfileHoldsBothKindsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.movie = Movie.objects.create(title="Heat", tmdb_poster_path="/heat.jpg")
        cls.show = TvShow.objects.create(
            tmdb_id=1396, title="Breaking Bad", tmdb_poster_path="/bb.jpg"
        )

    def url(self, tab):
        return reverse("actor", args=["alice"]) + f"?tab={tab}"

    def test_a_watched_show_sits_on_the_watched_tab_beside_the_films(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHED)

        response = self.client.get(self.url("watched"))

        self.assertContains(response, reverse("movie_details", args=[self.movie.id]))
        self.assertContains(response, self.show.get_absolute_url())

    def test_a_show_under_way_has_a_shelf_of_its_own(self):
        # A series is watched only once every announced episode has been: not among the finished.
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)

        self.assertContains(self.client.get(self.url("watching")), self.show.get_absolute_url())
        self.assertNotContains(self.client.get(self.url("watched")), self.show.get_absolute_url())

    def test_a_wished_show_sits_on_the_watchlist_and_not_the_watched_tab(self):
        # Meaning to watch is written on the intention axis alone: it claims nothing as seen.
        TvWatchlist.objects.create(user=self.user, show=self.show)

        self.assertContains(self.client.get(self.url("watchlist")), self.show.get_absolute_url())
        self.assertNotContains(self.client.get(self.url("watched")), self.show.get_absolute_url())

    def test_a_watched_show_put_back_on_the_list_sits_on_both_tabs(self):
        # Two tables, two answers: a series finished and set aside to rewatch is on both shelves.
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHED)
        TvWatchlist.objects.create(user=self.user, show=self.show)

        self.assertContains(self.client.get(self.url("watched")), self.show.get_absolute_url())
        self.assertContains(self.client.get(self.url("watchlist")), self.show.get_absolute_url())

    def test_a_dropped_show_sits_on_neither_grid(self):
        # Giving up on a series holds it off the watched grid and says nothing about the list.
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.DROPPED)

        self.assertNotContains(self.client.get(self.url("watched")), self.show.get_absolute_url())
        self.assertNotContains(self.client.get(self.url("watchlist")), self.show.get_absolute_url())

    def test_the_watched_count_adds_the_films_and_the_shows_together(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHED)

        response = self.client.get(self.url("watched"))

        self.assertEqual(response.context["counts"]["watched"], 2)

    def test_the_grids_order_films_and_shows_together_by_recency(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHED)

        body = self.client.get(self.url("watched")).content.decode()

        self.assertLess(
            body.index(self.show.get_absolute_url()),
            body.index(reverse("movie_details", args=[self.movie.id])),
        )

    def test_a_wished_film_and_a_wished_show_share_the_watchlist(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        TvWatchlist.objects.create(user=self.user, show=self.show)

        response = self.client.get(self.url("watchlist"))

        self.assertEqual(response.context["counts"]["watchlist"], 2)
        self.assertContains(response, reverse("movie_details", args=[self.movie.id]))
        self.assertContains(response, self.show.get_absolute_url())
