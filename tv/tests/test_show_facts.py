"""What a show ingest keeps of TMDB beyond a title, and what the panel does with it."""

import datetime
from unittest.mock import Mock

from django.test import TestCase
from django.urls import reverse

from tv.models import TvShow
from tv.services.catalogue import SHOW_SECTIONS, ensure_show

ONE_PIECE = {
    "id": 37854,
    "name": "One Piece",
    "original_name": "ワンピース",
    "overview": "Monkey D. Luffy sets off.",
    "first_air_date": "1999-10-20",
    "next_episode_to_air": {"id": 1, "air_date": "2026-08-16"},
    "status": "Returning Series",
    "episode_run_time": [24],
    "original_language": "ja",
    "poster_path": "/poster.jpg",
    "vote_average": 8.7,
    "vote_count": 4000,
    "production_countries": [{"iso_3166_1": "JP", "name": "Japan"}],
    "networks": [{"id": 1, "name": "Fuji TV"}, {"id": 2, "name": "Tokai Television"}],
    "seasons": [{"season_number": 1, "name": "Season 1", "air_date": "1999-10-20"}],
    "external_ids": {"imdb_id": "tt0388629"},
    "keywords": {"results": [{"id": 210024, "name": "anime"}, {"id": 6091, "name": "pirate"}]},
}


def a_connector(details=ONE_PIECE):
    connector = Mock()
    connector.get_tv_details.return_value = details
    return connector


class ShowIngestTests(TestCase):
    def test_the_record_keeps_what_the_panel_reads(self):
        show = ensure_show(37854, connector=a_connector())

        self.assertEqual(show.original_title, "ワンピース")
        self.assertEqual(show.status, "Returning Series")
        self.assertEqual(show.next_air_date, datetime.date(2026, 8, 16))
        self.assertEqual(show.episode_runtime, 24)
        self.assertEqual(show.production_countries, [{"code": "JP", "name": "Japan"}])
        self.assertEqual(show.networks, ["Fuji TV", "Tokai Television"])

    def test_the_keywords_ride_along_with_the_show(self):
        connector = a_connector()

        ensure_show(37854, connector=connector)

        # Still one call: anime is read out of the same response as the seasons.
        connector.get_tv_details.assert_called_once_with(37854, append=SHOW_SECTIONS)

    def test_the_anime_keyword_is_what_marks_a_show_anime(self):
        show = ensure_show(37854, connector=a_connector())

        self.assertTrue(show.is_anime)

    def test_a_show_without_the_keyword_is_not_anime(self):
        details = {**ONE_PIECE, "keywords": {"results": [{"id": 6091, "name": "pirate"}]}}

        show = ensure_show(37854, connector=a_connector(details))

        self.assertFalse(show.is_anime)

    def test_a_payload_that_carried_no_keywords_leaves_the_flag_alone(self):
        # A call made without that section must not quietly un-anime a show that
        # an earlier, complete one had marked.
        TvShow.objects.create(tmdb_id=37854, title="One Piece", is_anime=True)
        details = {k: v for k, v in ONE_PIECE.items() if k != "keywords"}

        show = ensure_show(37854, connector=a_connector(details))

        self.assertTrue(show.is_anime)

    def test_a_show_that_lists_no_runtime_takes_its_last_episodes(self):
        unlisted = {**ONE_PIECE, "episode_run_time": []}
        for details, minutes in (
            ({**unlisted, "last_episode_to_air": {"id": 2, "runtime": 52}}, 52),
            # A finale runs long: the next episode is the likelier length.
            (
                {
                    **unlisted,
                    "next_episode_to_air": {"id": 3, "runtime": 45},
                    "last_episode_to_air": {"id": 2, "runtime": 90},
                },
                45,
            ),
            ({**unlisted, "last_episode_to_air": {"id": 2, "runtime": None}}, None),
            (unlisted, None),
        ):
            with self.subTest(minutes=minutes):
                TvShow.objects.filter(tmdb_id=37854).delete()
                show = ensure_show(37854, connector=a_connector(details))
                self.assertEqual(show.episode_runtime, minutes)

    def test_nothing_scheduled_means_no_next_air_date(self):
        details = {**ONE_PIECE, "next_episode_to_air": None}

        show = ensure_show(37854, connector=a_connector(details))

        self.assertIsNone(show.next_air_date)


class ShowPanelTests(TestCase):
    def test_the_panel_reaches_the_show_page(self):
        show = TvShow.objects.create(
            tmdb_id=37854,
            title="One Piece",
            original_title="ワンピース",
            status="Returning Series",
            episode_runtime=24,
            original_language="ja",
            is_anime=True,
            networks=["Fuji TV"],
            production_countries=[{"code": "JP", "name": "Japan"}],
        )
        # A row saved a moment ago is not stale, so the page draws its panel
        # without reaching for TMDB.

        response = self.client.get(reverse("tv_show", args=[show.id]))

        self.assertContains(response, "media-facts")
        self.assertContains(response, "Anime")
        self.assertContains(response, "Fuji TV")
        self.assertContains(response, "24 minutes")

    def test_folded_on_a_phone_it_says_what_the_show_is_in_one_line(self):
        show = TvShow.objects.create(
            tmdb_id=37854,
            title="One Piece",
            status="Ended",
            is_anime=True,
            networks=["Fuji TV"],
            production_countries=[{"code": "JP", "name": "Japan"}],
        )

        body = self.client.get(reverse("tv_show", args=[show.id])).content.decode()

        teaser = body.split('class="media-facts-teaser"')[1].split("</span>\n")[0]
        self.assertIn("Anime", teaser)
        self.assertIn("Ended", teaser)
        self.assertIn("Japan", teaser)
        self.assertNotIn("Fuji TV", teaser)
