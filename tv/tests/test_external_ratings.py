"""External rating badges on the TV pages: a show gets Rotten Tomatoes and TMDB,
an episode the TMDB episode score, a season nothing. No test touches the network.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from moviebuff.ratings import make_badge, tv_cache_key
from tv.models import TvEpisode, TvExternalId, TvSeason, TvShow
from tv.services import show_external_ids, show_more_at, tv_rating_strip, warm_tv_ratings


class ShowMoreAtTests(TestCase):
    def test_a_show_links_out_to_tmdb_imdb_and_thetvdb_when_their_ids_are_known(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        TvExternalId.objects.create(show=show, provider="imdb", value="tt0903747")
        TvExternalId.objects.create(show=show, provider="tvdb", value="81189")
        links = show_more_at(show, show_external_ids(show))
        self.assertEqual([link["source"] for link in links], ["tmdb", "imdb", "tvdb"])
        self.assertEqual(links[0]["url"], "https://www.themoviedb.org/tv/1396")
        self.assertEqual(links[1]["url"], "https://www.imdb.com/title/tt0903747/")
        self.assertEqual(links[2]["url"], "https://thetvdb.com/dereferrer/series/81189")

    def test_a_show_with_no_outside_ids_still_links_to_tmdb(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        self.assertEqual(
            [link["source"] for link in show_more_at(show, show_external_ids(show))], ["tmdb"]
        )


class TvRatingStripTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.show = TvShow.objects.create(
            tmdb_id=1399, title="Game of Thrones", tmdb_vote_average=8.4, tmdb_vote_count=22000
        )
        self.season = TvSeason.objects.create(show=self.show, season_number=1)
        self.episode = TvEpisode.objects.create(
            season=self.season, episode_number=1, tmdb_episode_id=63056
        )

    def test_a_show_cold_shows_its_tmdb_score_and_asks_for_the_rest(self):
        strip = tv_rating_strip(self.show, "show")
        self.assertFalse(strip["ratings_warm"])
        self.assertEqual([b["source"] for b in strip["rating_badges"]], ["tmdb"])

    def test_a_season_has_no_external_source_and_asks_for_nothing(self):
        strip = tv_rating_strip(self.season, "season")
        self.assertTrue(strip["ratings_warm"])
        self.assertEqual(strip["rating_badges"], [])

    def test_an_episode_cold_carries_no_score_until_the_fragment_fetches_it(self):
        strip = tv_rating_strip(self.episode, "episode")
        self.assertFalse(strip["ratings_warm"])
        self.assertEqual(strip["rating_badges"], [])

    def test_a_warm_subject_is_served_from_cache(self):
        cache.set(tv_cache_key("show", self.show.pk), [make_badge("rt_critic", 90)])
        strip = tv_rating_strip(self.show, "show")
        self.assertTrue(strip["ratings_warm"])
        self.assertEqual([b["source"] for b in strip["rating_badges"]], ["rt_critic"])


class WarmTvRatingsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.show = TvShow.objects.create(
            tmdb_id=1399, title="Game of Thrones", tmdb_vote_average=8.4, tmdb_vote_count=22000
        )
        self.season = TvSeason.objects.create(show=self.show, season_number=1)
        self.episode = TvEpisode.objects.create(
            season=self.season, episode_number=1, tmdb_episode_id=63056
        )

    @patch("moviebuff.ratings.RottenTomatoesConnector")
    def test_a_show_folds_rotten_tomatoes_in_beside_tmdb(self, rt_cls):
        rt_cls.return_value.get_tv_ratings.return_value = {
            "critics_score": 89,
            "audience_score": 85,
            "certified_fresh": True,
            "url": "https://www.rottentomatoes.com/tv/game_of_thrones",
        }
        badges = warm_tv_ratings(self.show, "show")
        self.assertEqual([b["source"] for b in badges], ["rt_critic", "rt_audience", "tmdb"])

    @patch("moviebuff.ratings.TMDbConnector")
    def test_an_episode_takes_the_tmdb_episode_score(self, tmdb_cls):
        tmdb_cls.return_value.get_tv_episode_details.return_value = {
            "vote_average": 8.9,
            "vote_count": 1200,
        }
        badges = warm_tv_ratings(self.episode, "episode")
        self.assertEqual([b["source"] for b in badges], ["tmdb"])
        self.assertEqual(badges[0]["display"], "8.9")

    def test_a_season_fetches_nothing(self):
        self.assertEqual(warm_tv_ratings(self.season, "season"), [])


class TvRatingViewTests(TestCase):
    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))
        cache.clear()
        self.addCleanup(cache.clear)
        self.show = TvShow.objects.create(
            tmdb_id=1399, title="Game of Thrones", tmdb_vote_average=8.4, tmdb_vote_count=22000
        )
        self.season = TvSeason.objects.create(show=self.show, season_number=1)
        self.episode = TvEpisode.objects.create(
            season=self.season, episode_number=1, name="Winter Is Coming", tmdb_episode_id=63056
        )

    def test_the_show_page_shows_the_tmdb_badge_and_wires_the_fragment(self):
        response = self.client.get(self.show.get_absolute_url())
        self.assertContains(response, "rating-badge--tmdb")
        self.assertContains(response, reverse("tv_ratings", args=["show", self.show.id]))

    def test_the_show_page_lists_where_else_to_find_it(self):
        response = self.client.get(self.show.get_absolute_url())
        self.assertContains(response, "https://www.themoviedb.org/tv/1399")
        self.assertContains(response, 'aria-label="TMDB"')

    @patch("moviebuff.ratings.RottenTomatoesConnector")
    def test_the_fragment_returns_the_fetched_badges(self, rt_cls):
        rt_cls.return_value.get_tv_ratings.return_value = {
            "critics_score": 89,
            "audience_score": 85,
            "certified_fresh": True,
            "url": "https://www.rottentomatoes.com/tv/game_of_thrones",
        }
        response = self.client.get(reverse("tv_ratings", args=["show", self.show.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "rating-badge--rt_critic")
        self.assertContains(response, "89%")
