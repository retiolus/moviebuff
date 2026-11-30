"""Reading a series' announced episodes again, which no other path ever does."""

import datetime
from unittest.mock import Mock, patch

from django.test import TestCase

from tv.models import TvEpisode, TvSeason, TvShow
from tv.services.catalogue import CALENDAR_SEASONS, ensure_season, refresh_show_calendar

TODAY = datetime.date(2026, 9, 6)

SHOW = {
    "name": "Severance",
    "overview": "",
    "first_air_date": "2022-02-18",
    "status": "Returning Series",
    "episode_run_time": [50],
    "next_episode_to_air": {"season_number": 3, "air_date": "2026-09-18"},
    "last_episode_to_air": {"season_number": 3, "air_date": "2026-09-11"},
    "seasons": [
        {"season_number": 0, "name": "Specials", "air_date": "2022-03-01", "episode_count": 4},
        {"season_number": 1, "name": "Season 1", "air_date": "2022-02-18", "episode_count": 9},
        {"season_number": 3, "name": "Season 3", "air_date": "2026-09-04", "episode_count": 10},
    ],
    "external_ids": {"imdb_id": "tt11280740"},
    "watch/providers": {"results": {"FR": {"flatrate": [{"provider_name": "Apple TV+"}]}}},
}

SEASON_THREE = {
    "name": "Season 3",
    "air_date": "2026-09-04",
    "episodes": [
        {"episode_number": 1, "id": 91, "name": "One", "air_date": "2026-09-04"},
        {"episode_number": 2, "id": 92, "name": "Two", "air_date": "2026-09-11"},
        {"episode_number": 3, "id": 93, "name": "Three", "air_date": "2026-09-18"},
    ],
}


def a_connector(show=None, season=None):
    connector = Mock()
    connector.get_tv_details.return_value = show or SHOW
    connector.get_tv_season_details.return_value = season or SEASON_THREE
    return connector


class RefreshSeasonEpisodesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")

    def setUp(self):
        # Already read with its translations and credits, so a page would call
        # it current.
        self.season = TvSeason.objects.create(
            show=self.show, season_number=3, episode_count=3, translations={}, credits_read=True
        )

    def test_a_season_that_looks_complete_is_read_again(self):
        for number in (1, 2, 3):
            TvEpisode.objects.create(
                season=self.season, episode_number=number, air_date=datetime.date(2026, 1, 1)
            )
        connector = a_connector()

        # ensure_season is right to stop here: every episode TMDB counted is
        # catalogued. The calendar is about the date, and the date has moved.
        ensure_season(self.show, 3, connector=connector)
        self.assertFalse(connector.get_tv_season_details.called)

        refresh_show_calendar(self.show, connector=connector, today=TODAY)

        self.assertTrue(connector.get_tv_season_details.called)

    def test_a_date_that_slipped_is_picked_up(self):
        TvEpisode.objects.create(
            season=self.season, episode_number=3, air_date=datetime.date(2026, 9, 25)
        )

        refresh_show_calendar(self.show, connector=a_connector(), today=TODAY)

        episode = TvEpisode.objects.get(season__show=self.show, episode_number=3)
        self.assertEqual(episode.air_date, datetime.date(2026, 9, 18))

    def test_a_series_nobody_opened_gains_the_episodes_still_to_air(self):
        # Nothing else in the app writes an episode row without somebody opening
        # a season, so without this a Watching shelf has no future to show.
        self.assertEqual(TvEpisode.objects.count(), 0)

        refresh_show_calendar(self.show, connector=a_connector(), today=TODAY)

        self.assertEqual(
            sorted(TvEpisode.objects.values_list("air_date", flat=True)),
            [
                datetime.date(2026, 9, 4),
                datetime.date(2026, 9, 11),
                datetime.date(2026, 9, 18),
            ],
        )

    def test_only_the_seasons_that_can_still_air_are_opened(self):
        connector = a_connector()

        refresh_show_calendar(self.show, connector=connector, today=TODAY)

        asked = {call.args[1] for call in connector.get_tv_season_details.call_args_list}
        self.assertEqual(asked, {3})
        self.assertLessEqual(len(asked), CALENDAR_SEASONS)

    def test_a_series_between_seasons_reads_the_latest_one_it_has(self):
        show = {**SHOW, "next_episode_to_air": None, "last_episode_to_air": None}
        connector = a_connector(show=show)

        refresh_show_calendar(self.show, connector=connector, today=TODAY)

        asked = {call.args[1] for call in connector.get_tv_season_details.call_args_list}
        # Never season 0: specials collect everything a series ever put out
        # beside its run, and their dates are years old.
        self.assertEqual(asked, {3})

    def test_a_refresh_files_where_a_subscription_carries_the_series(self):
        with patch("tv.services.catalogue.served_countries", return_value={"FR"}):
            refresh_show_calendar(self.show, connector=a_connector(), today=TODAY)

        self.show.refresh_from_db()
        self.assertEqual(
            self.show.watch_providers, {"FR": [{"name": "Apple TV+", "logo": "", "free": False}]}
        )

    def test_tmdb_being_out_leaves_the_series_alone(self):
        connector = a_connector()
        connector.get_tv_details.return_value = None

        self.assertEqual(refresh_show_calendar(self.show, connector=connector, today=TODAY), 0)
        self.assertFalse(connector.get_tv_season_details.called)
