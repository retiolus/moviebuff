"""A search result says where the reader already has it, in the words their shelves use."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from moviebuff.tests.tmdb_answers import by_endpoint
from movies.models import Movie, Watched, Watchlist
from tv.models import TvProgress, TvSeason, TvShow, TvWatchlist

RESULTS = [
    {"media_type": "movie", "id": 550, "title": "Fight Club"},
    {"media_type": "movie", "id": 551, "title": "Fight Night"},
    {"media_type": "tv", "id": 1396, "name": "Fight Series"},
]


class SearchShelvesTests(TestCase):
    def setUp(self):
        cache.clear()
        patcher = patch("moviebuff.catalogue_search.TMDbConnector")
        connector = patcher.start().return_value
        self.addCleanup(patcher.stop)
        extras = patch("moviebuff.search._attach_movie_extras")
        extras.start()
        self.addCleanup(extras.stop)
        connector.search_page.side_effect = by_endpoint(RESULTS)
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.other = get_user_model().objects.create_user("bob", password="pwd")
        self.fight_club = Movie.objects.create(tmdb_id=550, title="Fight Club")
        self.fight_night = Movie.objects.create(tmdb_id=551, title="Fight Night")
        self.series = TvShow.objects.create(tmdb_id=1396, title="Fight Series")

    def shelves(self, user=None):
        if user:
            self.client.force_login(user)
        response = self.client.get(reverse("search"), {"q": "fight"})
        return {card["tmdb_id"]: card["shelves"] for card in response.context["page_obj"]}, response

    def test_a_film_the_reader_watched_says_so(self):
        Watched.objects.create(user=self.user, movie=self.fight_club, watched_date=timezone.now())

        shelves, response = self.shelves(self.user)

        self.assertEqual(shelves[550], {"watched"})
        self.assertContains(response, "bi-check2")

    def test_a_film_on_the_reader_s_list_says_so(self):
        Watchlist.objects.create(user=self.user, movie=self.fight_night)

        shelves, response = self.shelves(self.user)

        self.assertEqual(shelves[551], {"watchlist"})
        self.assertContains(response, "In your watchlist")

    def test_a_film_taken_off_the_list_is_no_longer_on_it(self):
        Watchlist.objects.create(user=self.user, movie=self.fight_night, removed_at=timezone.now())

        shelves, _ = self.shelves(self.user)

        self.assertEqual(shelves[551], set())

    def test_a_series_on_the_reader_s_list_says_so(self):
        TvWatchlist.objects.create(user=self.user, show=self.series)

        shelves, _ = self.shelves(self.user)

        self.assertEqual(shelves[1396], {"watchlist"})

    def test_a_series_stands_where_its_seasons_do_until_given_up(self):
        season = TvSeason.objects.create(show=self.series, season_number=1)
        TvProgress.objects.create(user=self.user, season=season, state=TvProgress.WATCHING)

        self.assertEqual(self.shelves(self.user)[0][1396], {"watching"})

        TvProgress.objects.create(user=self.user, show=self.series, state=TvProgress.DROPPED)

        self.assertEqual(self.shelves()[0][1396], set())

    def test_somebody_else_s_shelves_are_not_the_reader_s(self):
        Watched.objects.create(user=self.other, movie=self.fight_club, watched_date=timezone.now())

        shelves, _ = self.shelves(self.user)

        self.assertEqual(shelves[550], set())

    def test_a_guest_sees_no_shelves(self):
        Watched.objects.create(user=self.user, movie=self.fight_club, watched_date=timezone.now())

        shelves, response = self.shelves()

        self.assertEqual(shelves[550], set())
        self.assertNotContains(response, "bi-check2")

    def test_the_shelves_cost_the_same_however_full_they_are(self):
        self.client.force_login(self.user)
        # The day's first visit is noted once; what follows is what the shelves cost.
        self.queries()
        cache.clear()
        Watched.objects.create(user=self.user, movie=self.fight_club, watched_date=timezone.now())
        one = self.queries()
        cache.clear()
        Watched.objects.create(user=self.user, movie=self.fight_night, watched_date=timezone.now())
        Watchlist.objects.create(user=self.user, movie=self.fight_night)

        self.assertEqual(self.queries(), one)

    def queries(self):
        with CaptureQueriesContext(connection) as context:
            self.client.get(reverse("search"), {"q": "fight"})
        return len(context.captured_queries)
