"""The two addresses that turn a TMDB number into a page here, and what they cost.

Both are counted against the search's budget; a title already held is not.
"""

import datetime
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from moviebuff.search import SEARCH_RATELIMIT, may_search
from movies.models import Movie
from tv.models import TvShow

# What the test client says it is calling from, which is what a budget counts per.
CLIENT = "127.0.0.1"


class TmdbDoorBudgetTests(TestCase):
    """What each door spends, what it refuses, and what it hands a reader instead."""

    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))
        # The budget is counted in the cache, which no test rolls back.
        cache.clear()

    def _spend_the_budget(self):
        """Leave this client with nothing left to spend on TMDB this minute."""
        for _ in range(SEARCH_RATELIMIT):
            may_search(CLIENT)

    def test_a_film_already_catalogued_opens_off_a_spent_budget(self):
        movie = Movie.objects.create(
            tmdb_id=550, title="Fight Club", overview="", tmdb_poster_path=""
        )
        self._spend_the_budget()

        with patch("movies.services.TMDbConnector") as connector_cls:
            response = self.client.get(reverse("handle_movie_redirect", args=[550]))

        self.assertRedirects(
            response,
            reverse("movie_details", args=[movie.id]),
            fetch_redirect_response=False,
        )
        connector_cls.assert_not_called()

    def test_a_show_already_catalogued_opens_off_a_spent_budget(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        self._spend_the_budget()

        with patch("tv.services.catalogue.TMDbConnector") as connector_cls:
            response = self.client.get(reverse("tv_tmdb_redirect", args=[1396]))

        self.assertRedirects(response, show.get_absolute_url(), fetch_redirect_response=False)
        connector_cls.assert_not_called()

    def test_a_film_the_catalogue_lacks_is_refused_rather_than_fetched(self):
        self._spend_the_budget()

        with patch("movies.services.TMDbConnector") as connector_cls:
            response = self.client.get(reverse("handle_movie_redirect", args=[1241132]))

        self.assertContains(response, "Too many searches at once", status_code=429)
        connector_cls.assert_not_called()
        self.assertFalse(Movie.objects.filter(tmdb_id=1241132).exists())

    def test_a_show_the_catalogue_lacks_is_refused_rather_than_fetched(self):
        self._spend_the_budget()

        with patch("tv.services.catalogue.TMDbConnector") as connector_cls:
            response = self.client.get(reverse("tv_tmdb_redirect", args=[555]))

        self.assertContains(response, "Too many searches at once", status_code=429)
        connector_cls.assert_not_called()
        self.assertFalse(TvShow.objects.filter(tmdb_id=555).exists())

    def test_a_refusal_hands_the_reader_the_search_rather_than_an_error(self):
        self._spend_the_budget()

        with patch("movies.services.TMDbConnector"):
            response = self.client.get(reverse("handle_movie_redirect", args=[1241132]))

        # The page owed to a reader who followed a link: somewhere to type the title, not a stack
        # trace.
        self.assertTemplateUsed(response, "moviebuff/search_results.html")
        self.assertContains(response, 'id="search-q"', status_code=429)

    def test_the_two_doors_and_the_search_draw_on_one_budget(self):
        # Nothing here is catalogued, so every one leaves the building: what is counted is the
        # asking.
        with patch("movies.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.get_movie_details.side_effect = requests.Timeout
            for tmdb_id in range(1, SEARCH_RATELIMIT + 1):
                door = self.client.get(reverse("handle_movie_redirect", args=[tmdb_id]))
                self.assertEqual(door.status_code, 404)

        with patch("tv.services.catalogue.TMDbConnector") as tv_connector:
            show_door = self.client.get(reverse("tv_tmdb_redirect", args=[555]))
        with patch("moviebuff.catalogue_search.TMDbConnector") as search_connector:
            search = self.client.get(reverse("search"), {"q": "fight"})

        self.assertEqual(show_door.status_code, 429)
        tv_connector.assert_not_called()
        self.assertContains(search, "Too many searches at once")
        search_connector.return_value.search_page.assert_not_called()

    def test_a_show_too_old_to_be_fresh_is_still_handed_on_without_a_call(self):
        # The door finds the page and the page refreshes it: asking TMDB here too would charge the
        # budget for a held title.
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        TvShow.objects.filter(pk=show.pk).update(
            updated_at=timezone.now() - datetime.timedelta(days=30)
        )
        self._spend_the_budget()

        with patch("tv.services.catalogue.TMDbConnector") as connector_cls:
            response = self.client.get(reverse("tv_tmdb_redirect", args=[1396]))

        self.assertRedirects(response, show.get_absolute_url(), fetch_redirect_response=False)
        connector_cls.assert_not_called()

    def test_a_reader_following_a_link_is_never_the_one_stopped(self):
        for _ in range(SEARCH_RATELIMIT - 1):
            may_search(CLIENT)

        with patch("movies.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.get_movie_details.return_value = {
                "id": 1241132,
                "title": "Johnny English 4",
            }
            response = self.client.get(reverse("handle_movie_redirect", args=[1241132]))

        movie = Movie.objects.get(tmdb_id=1241132)
        self.assertRedirects(
            response,
            reverse("movie_details", args=[movie.id]),
            fetch_redirect_response=False,
        )
