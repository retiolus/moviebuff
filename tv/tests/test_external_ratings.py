"""External rating badges on the TV pages: a show gets Rotten Tomatoes and TMDB,
an episode the TMDB episode score, a season nothing. No test touches the network.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from moviebuff.ratings import make_badge, tv_cache_key
from tv.models import TvEpisode, TvExternalId, TvSeason, TvShow, subject_field
from tv.services.title_page import (
    episode_more_at,
    external_ids_of,
    season_more_at,
    show_more_at,
    tv_rating_strip,
    warm_tv_ratings,
)


class MoreAtTests(TestCase):
    """The catalogues a series, a season and an episode link out to, from the numbers held."""

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=2)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=5)
        cls.bare = TvShow.objects.create(tmdb_id=1397, title="Nothing known")
        cls.bare_season = TvSeason.objects.create(show=cls.bare, season_number=1)
        cls.bare_episode = TvEpisode.objects.create(season=cls.bare_season, episode_number=1)
        for subject, provider, value in (
            (cls.show, "imdb", "tt0903747"),
            (cls.show, "wikidata", "Q1079"),
            (cls.show, "tvdb", "81189"),
            (cls.show, "tvmaze", "169"),
            (cls.show, "trakt", "breaking-bad"),
            (cls.show, "allocine", "3517"),
            (cls.show, "mal", "100"),
            (cls.show, "anilist", "200"),
            (cls.show, "anidb", "300"),
            (cls.show, "P1234", "kept-unlinked"),
            # A season aired in parts holds a number per part: its first is linked.
            (cls.season, "mal", "1010"),
            (cls.season, "mal", "101"),
            (cls.season, "mal", "205"),
            (cls.season, "anilist", "201"),
            (cls.season, "anilist", "330"),
            (cls.season, "imdb", "tt0000002"),
            (cls.episode, "imdb", "tt1232248"),
            (cls.episode, "tvdb_episode", "349232"),
        ):
            TvExternalId.objects.create(
                provider=provider, value=value, **{subject_field(subject): subject}
            )

    def links(self, subject):
        if isinstance(subject, TvShow):
            return show_more_at(subject, external_ids_of(subject))
        more_at = season_more_at if isinstance(subject, TvSeason) else episode_more_at
        return more_at(subject, external_ids_of(subject.show))

    def test_each_level_links_to_the_catalogues_that_number_it(self):
        expected = {
            self.show: [
                ("tmdb", "https://www.themoviedb.org/tv/1396"),
                ("imdb", "https://www.imdb.com/title/tt0903747/"),
                ("wikidata", "https://www.wikidata.org/wiki/Q1079"),
                ("tvdb", "https://thetvdb.com/dereferrer/series/81189"),
                ("tvmaze", "https://www.tvmaze.com/shows/169"),
                ("trakt", "https://trakt.tv/shows/breaking-bad"),
                ("allocine", "https://www.allocine.fr/series/ficheserie_gen_cserie=3517.html"),
                ("mal", "https://myanimelist.net/anime/100"),
                ("anilist", "https://anilist.co/anime/200"),
            ],
            # The series' own numbers name the whole of it: a season keeps the
            # anime numbers filed on it, and never the series' IMDb or Wikidata.
            self.season: [
                ("tmdb", "https://www.themoviedb.org/tv/1396/season/2"),
                ("trakt", "https://trakt.tv/shows/breaking-bad/seasons/2"),
                ("mal", "https://myanimelist.net/anime/101"),
                ("anilist", "https://anilist.co/anime/201"),
            ],
            self.episode: [
                ("tmdb", "https://www.themoviedb.org/tv/1396/season/2/episode/5"),
                ("imdb", "https://www.imdb.com/title/tt1232248/"),
                ("tvdb", "https://thetvdb.com/dereferrer/episode/349232"),
                ("trakt", "https://trakt.tv/shows/breaking-bad/seasons/2/episodes/5"),
            ],
        }
        for subject, links in expected.items():
            with self.subTest(level=subject_field(subject)):
                self.assertEqual(
                    [(link["source"], link["url"]) for link in self.links(subject)], links
                )

    def test_a_catalogue_without_a_number_here_is_not_linked(self):
        for subject in (self.bare, self.bare_season, self.bare_episode):
            with self.subTest(level=subject_field(subject)):
                self.assertEqual([link["source"] for link in self.links(subject)], ["tmdb"])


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
