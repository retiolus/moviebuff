"""Ingesting a show, its seasons and its episodes from TMDB, bounded per call."""

import datetime
from unittest.mock import Mock

from django.core.cache import cache
from django.test import TestCase

from tv.models import TvEpisode, TvExternalId, TvSeason, TvShow
from tv.services.catalogue import _upsert_episodes, ensure_episode, ensure_season, ensure_show

SHOW_DETAILS = {
    "id": 1399,
    "name": "Game of Thrones",
    "overview": "Nine noble families fight for control.",
    "first_air_date": "2011-04-17",
    "original_language": "en",
    "poster_path": "/poster.jpg",
    "vote_average": 8.4,
    "vote_count": 1000,
    "seasons": [
        {
            "season_number": 1,
            "name": "Season 1",
            "air_date": "2011-04-17",
            "poster_path": "/s1.jpg",
        },
        {"season_number": 2, "name": "Season 2", "air_date": "2012-04-01"},
    ],
    "external_ids": {"imdb_id": "tt0944947", "tvdb_id": 121361},
}

SEASON_DETAILS = {
    "season_number": 1,
    "name": "Season 1",
    "air_date": "2011-04-17",
    "poster_path": "/s1.jpg",
    "episodes": [
        {
            "id": 63056,
            "episode_number": 1,
            "name": "Winter Is Coming",
            "air_date": "2011-04-17",
            "still_path": "/e1.jpg",
        },
        {"id": 63057, "episode_number": 2, "name": "The Kingsroad", "air_date": "2011-04-24"},
    ],
}


def a_connector():
    connector = Mock()
    connector.get_tv_details.return_value = SHOW_DETAILS
    connector.get_tv_season_details.return_value = SEASON_DETAILS
    return connector


class EnsureShowTests(TestCase):
    def test_a_new_show_is_ingested_with_its_seasons_and_ids(self):
        connector = a_connector()
        show = ensure_show(1399, connector=connector)
        self.assertEqual(show.title, "Game of Thrones")
        self.assertEqual(show.tmdb_id, 1399)
        self.assertEqual(show.seasons.count(), 2)
        self.assertTrue(
            TvExternalId.objects.filter(provider="imdb", value="tt0944947", show=show).exists()
        )
        self.assertTrue(
            TvExternalId.objects.filter(provider="tvdb", value="121361", show=show).exists()
        )

    def test_the_ingesting_request_gets_a_date_and_not_the_string_tmdb_sent(self):
        # The very first visitor to a show used to be handed the row exactly as
        # it was written, air date included — a string, which the page's date
        # filter silently drops. The year vanished from the title on that one
        # request and appeared for everyone after.
        show = ensure_show(1399, connector=a_connector())

        self.assertEqual(show.first_air_date, datetime.date(2011, 4, 17))

    def test_a_fresh_show_is_served_without_a_second_fetch(self):
        connector = a_connector()
        ensure_show(1399, connector=connector)
        connector.get_tv_details.reset_mock()
        ensure_show(1399, connector=connector)
        connector.get_tv_details.assert_not_called()

    def test_a_tmdb_failure_returns_what_is_known(self):
        show = TvShow.objects.create(tmdb_id=1399, title="")
        connector = Mock()
        connector.get_tv_details.side_effect = ValueError("unreachable")
        self.assertEqual(ensure_show(1399, connector=connector), show)


class EnsureSeasonTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.connector = a_connector()
        cls.show = ensure_show(1399, connector=cls.connector)

    def setUp(self):
        # When a season was last read is kept in the cache, which no test rolls back.
        cache.clear()

    def test_a_season_gets_its_episodes_on_first_open(self):
        season = ensure_season(self.show, 1, connector=self.connector)
        self.assertEqual(season.episodes.count(), 2)
        episode = season.episodes.get(episode_number=1)
        self.assertEqual(episode.name, "Winter Is Coming")
        self.assertEqual(episode.tmdb_episode_id, 63056)

    def test_the_ingesting_request_gets_a_season_air_date_and_not_a_string(self):
        # The show's own dates were fixed first; a season kept the fault, so the
        # first visitor to one saw "First aired" with nothing after it. Its
        # episodes never did — the page reads those back out of the database.
        season = ensure_season(self.show, 1, connector=self.connector)

        self.assertEqual(season.air_date, datetime.date(2011, 4, 17))

    def test_episodes_are_not_refetched_once_present(self):
        ensure_season(self.show, 1, connector=self.connector)
        self.connector.get_tv_season_details.reset_mock()
        ensure_season(self.show, 1, connector=self.connector)
        self.connector.get_tv_season_details.assert_not_called()

    def test_a_season_tmdb_lists_no_episodes_for_is_read_once_an_hour_on_its_page(self):
        self.connector.get_tv_season_details.return_value = {"season_number": 2, "episodes": []}
        ensure_season(self.show, 2, connector=self.connector, opened=True)
        self.connector.get_tv_season_details.reset_mock()

        ensure_season(self.show, 2, connector=self.connector, opened=True)
        self.connector.get_tv_season_details.assert_not_called()

        # A hook or an import placing an episode still reads it at once.
        ensure_season(self.show, 2, connector=self.connector)
        self.connector.get_tv_season_details.assert_called()

    def test_ensure_episode_returns_the_canonical_episode(self):
        episode = ensure_episode(self.show, 1, 2, connector=self.connector)
        self.assertEqual(episode.episode_number, 2)
        self.assertEqual(episode.tmdb_episode_id, 63057)

    def test_a_season_short_of_its_episodes_is_refetched(self):
        # A still-airing season: catalogued with two episodes, but TMDB now says
        # it holds four (a show refresh having bumped the count).
        season = ensure_season(self.show, 1, connector=self.connector)
        self.assertEqual(season.episodes.count(), 2)
        TvSeason.objects.filter(pk=season.pk).update(episode_count=4)
        self.connector.get_tv_season_details.return_value = {
            "season_number": 1,
            "name": "Season 1",
            "episodes": [
                {"id": 63056 + i, "episode_number": i + 1, "name": f"E{i + 1}"} for i in range(4)
            ],
        }
        self.connector.get_tv_season_details.reset_mock()
        refreshed = ensure_season(self.show, 1, connector=self.connector)
        # Once as TMDB tells it, and once more in each other language the site
        # speaks — never once per episode.
        asked = [
            call.kwargs.get("language")
            for call in self.connector.get_tv_season_details.call_args_list
        ]
        self.assertEqual(asked, [None, "fr"])
        self.assertEqual(refreshed.episodes.count(), 4)


class UpsertEpisodesTests(TestCase):
    def test_a_moved_tmdb_id_skips_its_row_rather_than_500ing(self):
        # TMDB moves an episode id onto a slot a sibling still holds: the unique
        # anchor collides. The page it is read for must survive.
        show = TvShow.objects.create(tmdb_id=7, title="Show")
        season = TvSeason.objects.create(show=show, season_number=1)
        TvEpisode.objects.create(season=season, episode_number=1, tmdb_episode_id=100)
        TvEpisode.objects.create(season=season, episode_number=2, tmdb_episode_id=200)
        _upsert_episodes(season, [{"id": 200, "episode_number": 1, "name": "clash"}])
        self.assertEqual(season.episodes.count(), 2)
        self.assertEqual(season.episodes.get(episode_number=1).tmdb_episode_id, 100)
