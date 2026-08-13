"""External rating badges: parsing, matching, formatting and caching.

No test reaches the network — the HTTP layer (``connectors._http.request_json``)
and the connectors are mocked, so what is exercised is the real matching,
scaling and cache logic around them.
"""

from unittest.mock import patch
from urllib.parse import unquote

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from connectors.radarr_ratings_connector import RadarrRatingsConnector
from connectors.rottentomatoes_connector import RottenTomatoesConnector
from moviebuff.ratings import (
    FETCH_RATELIMIT,
    make_badge,
    may_fetch,
    movie_badges,
    movie_cache_key,
    movie_links,
    order_badges,
)
from movies.services import movie_rating_strip, warm_movie_ratings
from movies.tests.test_logging import complete_movie

RT_HITS = {
    "results": [
        {
            "hits": [
                {
                    "title": "Dune",
                    "releaseYear": 1984,
                    "vanity": "dune",
                    "rottenTomatoes": {"criticsScore": 61, "audienceScore": 72},
                },
                {
                    "title": "Dune",
                    "releaseYear": 2021,
                    "vanity": "dune_2021",
                    "rottenTomatoes": {
                        "criticsScore": 83,
                        "audienceScore": 90,
                        "certifiedFresh": True,
                    },
                },
            ]
        }
    ]
}

RADARR_FEED = [
    {
        "MovieRatings": {
            "Imdb": {"Value": 8.7, "Count": 2265276, "Type": "User"},
            "Tmdb": {"Value": 8.2, "Count": 28000, "Type": "User"},
            "Metacritic": {"Value": 73, "Count": 0, "Type": "User"},
            "RottenTomatoes": {"Value": 83, "Count": 0, "Type": "User"},
            "Trakt": {"Value": 8.78, "Count": 54916, "Type": "User"},
        }
    }
]


class RottenTomatoesConnectorTests(TestCase):
    @patch("connectors.rottentomatoes_connector.request_json", return_value=RT_HITS)
    def test_the_year_decides_between_two_titles_that_read_the_same(self, _req):
        rating = RottenTomatoesConnector().get_movie_ratings("Dune", 2021)
        self.assertEqual(rating["critics_score"], 83)
        self.assertEqual(rating["audience_score"], 90)
        self.assertEqual(rating["url"], "https://www.rottentomatoes.com/m/dune_2021")

    @patch("connectors.rottentomatoes_connector.request_json", return_value=RT_HITS)
    def test_a_show_lookup_queries_the_tv_index(self, req):
        RottenTomatoesConnector().get_tv_ratings("Dune", 2021)
        params = req.call_args.kwargs["json"]["requests"][0]["params"]
        self.assertIn('type:"tv"', unquote(params))

    @patch("connectors.rottentomatoes_connector.request_json")
    def test_a_scored_hit_is_preferred_over_a_bare_twin(self, req):
        req.return_value = {
            "results": [
                {
                    "hits": [
                        {"title": "Solaris", "releaseYear": 2002, "rottenTomatoes": {}},
                        {
                            "title": "Solaris",
                            "releaseYear": 2002,
                            "rottenTomatoes": {"criticsScore": 66, "audienceScore": 55},
                        },
                    ]
                }
            ]
        }
        rating = RottenTomatoesConnector().get_movie_ratings("Solaris", 2002)
        self.assertEqual(rating["critics_score"], 66)

    @patch("connectors.rottentomatoes_connector.request_json", return_value=RT_HITS)
    def test_a_title_nothing_matches_returns_nothing(self, _req):
        self.assertIsNone(RottenTomatoesConnector().get_movie_ratings("Totally Elsewhere", 2010))

    @patch("connectors.rottentomatoes_connector.request_json", return_value=None)
    def test_an_unreachable_search_returns_nothing(self, _req):
        self.assertIsNone(RottenTomatoesConnector().get_movie_ratings("Dune", 2021))


class RadarrRatingsConnectorTests(TestCase):
    @patch("connectors.radarr_ratings_connector.request_json", return_value=RADARR_FEED)
    def test_it_keeps_imdb_metacritic_and_trakt_and_drops_the_rest(self, _req):
        ratings = RadarrRatingsConnector().get_movie_ratings("tt0133093")
        self.assertEqual(ratings["imdb"], {"value": 8.7, "count": 2265276})
        self.assertEqual(ratings["metacritic"]["value"], 73)
        self.assertEqual(ratings["trakt"]["value"], 8.78)
        # TMDB is on the row and Rotten Tomatoes is read richer elsewhere.
        self.assertNotIn("tmdb", ratings)
        self.assertNotIn("rottentomatoes", ratings)

    def test_no_imdb_id_asks_nothing(self):
        self.assertIsNone(RadarrRatingsConnector().get_movie_ratings(""))

    @patch("connectors.radarr_ratings_connector.request_json", return_value=[])
    def test_an_empty_feed_returns_nothing(self, _req):
        self.assertIsNone(RadarrRatingsConnector().get_movie_ratings("tt0133093"))


class RatingBadgeTests(TestCase):
    def test_each_scale_reads_the_way_its_source_does(self):
        self.assertEqual(make_badge("rt_critic", 95)["display"], "95%")
        self.assertEqual(make_badge("imdb", 8.7)["display"], "8.7")
        self.assertEqual(make_badge("metacritic", 73)["display"], "73")

    def test_a_missing_score_or_unknown_source_makes_no_badge(self):
        self.assertIsNone(make_badge("tmdb", None))
        self.assertIsNone(make_badge("nonsense", 5))

    def test_a_rotten_tomatoes_zero_is_kept_but_a_points_zero_is_dropped(self):
        # 0% is a real Rotten Tomatoes verdict; a 0 on a /10 or /100 scale is a
        # title nobody has rated.
        self.assertEqual(make_badge("rt_critic", 0)["display"], "0%")
        self.assertIsNone(make_badge("tmdb", 0))
        self.assertIsNone(make_badge("imdb", 0.0))

    def test_a_non_numeric_score_is_a_missing_badge_not_a_crash(self):
        self.assertEqual(make_badge("imdb", "8.7")["display"], "8.7")
        self.assertIsNone(make_badge("imdb", "n/a"))

    def test_the_strip_is_ordered_and_carries_no_empties(self):
        strip = order_badges(
            [make_badge("imdb", 8.7), None, make_badge("rt_critic", 95), make_badge("tmdb", 8.2)]
        )
        self.assertEqual([b["source"] for b in strip], ["rt_critic", "imdb", "tmdb"])

    @patch("moviebuff.ratings.RadarrRatingsConnector")
    @patch("moviebuff.ratings.RottenTomatoesConnector")
    def test_a_movie_folds_every_source_into_one_ordered_strip(self, rt_cls, radarr_cls):
        rt_cls.return_value.get_movie_ratings.return_value = {
            "critics_score": 83,
            "audience_score": 90,
            "certified_fresh": True,
            "url": "https://www.rottentomatoes.com/m/dune_2021",
        }
        radarr_cls.return_value.get_movie_ratings.return_value = {
            "imdb": {"value": 8.7, "count": 100},
            "metacritic": {"value": 73, "count": 0},
            "trakt": {"value": 8.8, "count": 50},
        }
        badges = movie_badges(
            tmdb_id=693134, title="Dune", year=2021, imdb_id="tt1", vote_average=8.2, vote_count=10
        )
        self.assertEqual(
            [b["source"] for b in badges],
            ["rt_critic", "rt_audience", "imdb", "tmdb", "metacritic", "trakt"],
        )
        # The scored sources that have a page link out; the rest are plain.
        links = {b["source"]: b["url"] for b in badges}
        self.assertEqual(links["rt_critic"], "https://www.rottentomatoes.com/m/dune_2021")
        self.assertEqual(links["imdb"], "https://www.imdb.com/title/tt1/")
        self.assertEqual(links["tmdb"], "https://www.themoviedb.org/movie/693134")
        self.assertIsNone(links["metacritic"])
        self.assertIsNone(links["trakt"])

    def test_the_more_at_row_links_the_services_a_film_lives_on(self):
        links = movie_links(tmdb_id=693134, imdb_id="tt1")
        self.assertEqual([link["source"] for link in links], ["tmdb", "imdb", "letterboxd"])
        self.assertEqual(links[2]["url"], "https://letterboxd.com/tmdb/693134")


class MovieRatingStripTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.movie = complete_movie()

    def test_cold_it_shows_the_tmdb_score_and_asks_the_page_to_fetch_the_rest(self):
        strip = movie_rating_strip(self.movie)
        self.assertFalse(strip["ratings_warm"])
        self.assertEqual([b["source"] for b in strip["rating_badges"]], ["tmdb"])

    def test_warm_it_returns_the_whole_cached_strip(self):
        cache.set(movie_cache_key(self.movie.pk), [make_badge("imdb", 8.4)])
        strip = movie_rating_strip(self.movie)
        self.assertTrue(strip["ratings_warm"])
        self.assertEqual([b["source"] for b in strip["rating_badges"]], ["imdb"])

    @patch("moviebuff.ratings.RadarrRatingsConnector")
    @patch("moviebuff.ratings.RottenTomatoesConnector")
    def test_warming_fetches_once_then_serves_from_cache(self, rt_cls, radarr_cls):
        rt_cls.return_value.get_movie_ratings.return_value = None
        radarr_cls.return_value.get_movie_ratings.return_value = {
            "imdb": {"value": 8.4, "count": 100}
        }
        warm_movie_ratings(self.movie)
        warm_movie_ratings(self.movie)
        self.assertEqual(radarr_cls.return_value.get_movie_ratings.call_count, 1)


class MovieRatingsViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.movie = complete_movie()

    def test_the_page_shows_the_tmdb_badge_and_wires_the_fragment(self):
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))
        self.assertContains(response, "rating-badge--tmdb")
        self.assertContains(response, reverse("movie_ratings", args=[self.movie.id]))

    def test_the_page_lists_where_else_to_find_the_film(self):
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))
        self.assertContains(response, "https://letterboxd.com/tmdb/550")
        self.assertContains(response, 'aria-label="Letterboxd"')
        self.assertContains(response, "https://www.imdb.com/title/tt0137523/")

    def test_a_movie_i_can_open_on_its_pages(self):
        # The TMDB badge itself links out now, not only the "More at" row.
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))
        self.assertContains(response, 'href="https://www.themoviedb.org/movie/550"')

    @patch("moviebuff.ratings.RadarrRatingsConnector")
    @patch("moviebuff.ratings.RottenTomatoesConnector")
    def test_the_fragment_returns_the_fetched_badges(self, rt_cls, radarr_cls):
        rt_cls.return_value.get_movie_ratings.return_value = {
            "critics_score": 83,
            "audience_score": 90,
            "certified_fresh": True,
            "url": "https://www.rottentomatoes.com/m/dune",
        }
        radarr_cls.return_value.get_movie_ratings.return_value = None
        response = self.client.get(reverse("movie_ratings", args=[self.movie.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "rating-badge--rt_critic")
        self.assertContains(response, "83%")

    @patch("moviebuff.ratings.RottenTomatoesConnector")
    @patch("movies.services.may_fetch", return_value=False)
    def test_a_throttled_cold_request_reaches_out_to_nobody(self, _may, rt_cls):
        response = self.client.get(reverse("movie_ratings", args=[self.movie.id]))
        self.assertEqual(response.status_code, 200)
        rt_cls.return_value.get_movie_ratings.assert_not_called()


class RatingFetchThrottleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_a_client_may_fetch_up_to_the_limit_then_is_held_off(self):
        ip = "203.0.113.7"
        self.assertTrue(all(may_fetch(ip) for _ in range(FETCH_RATELIMIT)))
        self.assertFalse(may_fetch(ip))

    def test_a_client_without_an_address_is_never_throttled(self):
        self.assertTrue(may_fetch(""))
