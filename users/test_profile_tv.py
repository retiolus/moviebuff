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
        # It used to sit with the things they had seen. Now that a series is only
        # watched once every announced episode has been, that would have put
        # almost every series still coming out among the finished ones.
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)

        self.assertContains(self.client.get(self.url("watching")), self.show.get_absolute_url())
        self.assertNotContains(self.client.get(self.url("watched")), self.show.get_absolute_url())

    def test_a_wished_show_sits_on_the_watchlist_and_not_the_watched_tab(self):
        # Meaning to watch is written on the intention axis alone: it puts the
        # show on the list without ever claiming any of it has been seen.
        TvWatchlist.objects.create(user=self.user, show=self.show)

        self.assertContains(self.client.get(self.url("watchlist")), self.show.get_absolute_url())
        self.assertNotContains(self.client.get(self.url("watched")), self.show.get_absolute_url())

    def test_a_watched_show_put_back_on_the_list_sits_on_both_tabs(self):
        # The regression the split of TvShelf was made for: one column could not
        # hold an intention and a fact at once, so the list hid what had been
        # watched and a wish held a series off the watched grid. Two tables, two
        # independent answers — a series finished and set aside to rewatch is on
        # both shelves at the same time.
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHED)
        TvWatchlist.objects.create(user=self.user, show=self.show)

        self.assertContains(self.client.get(self.url("watched")), self.show.get_absolute_url())
        self.assertContains(self.client.get(self.url("watchlist")), self.show.get_absolute_url())

    def test_a_dropped_show_sits_on_neither_grid(self):
        # Giving up on a series is the one standing that still holds it off the
        # watched grid, and it says nothing about the list either.
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.DROPPED)

        self.assertNotContains(self.client.get(self.url("watched")), self.show.get_absolute_url())
        self.assertNotContains(self.client.get(self.url("watchlist")), self.show.get_absolute_url())

    def test_the_watched_count_adds_the_films_and_the_shows_together(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHED)

        response = self.client.get(self.url("watched"))

        # The tab badge counts both: one film and one show.
        self.assertEqual(response.context["counts"]["watched"], 2)

    def test_the_grids_order_films_and_shows_together_by_recency(self):
        # The film is marked first, the show after it, so the show leads.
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
