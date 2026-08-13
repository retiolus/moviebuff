"""The catalogue pages render, and search reaches TMDB without hitting it in a test."""

from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from tv.models import TvEpisode, TvSeason, TvShow


class CataloguePageTests(TestCase):
    def setUp(self):
        self.show = TvShow.objects.create(
            tmdb_id=1399, title="Game of Thrones", overview="Nine noble families."
        )
        self.season = TvSeason.objects.create(show=self.show, season_number=1, name="Season 1")
        self.episode = TvEpisode.objects.create(
            season=self.season, episode_number=1, name="Winter Is Coming", tmdb_episode_id=63056
        )

    def test_the_old_landing_forwards_off_the_retired_tv_section(self):
        # There is no TV landing any more; /tv/ forwards to the member's own page.
        self.assertEqual(self.client.get(reverse("tv_home")).status_code, 302)

    def test_the_show_page_lists_its_seasons(self):
        response = self.client.get(self.show.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Game of Thrones")
        self.assertContains(response, "Season 1")

    def test_the_season_page_lists_its_episodes(self):
        response = self.client.get(self.season.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Winter Is Coming")

    def test_the_episode_page_renders(self):
        response = self.client.get(self.episode.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Winter Is Coming")


class LegacySearchTests(TestCase):
    """Finding a show is the one catalogue search now; the show-only address forwards there."""

    def test_the_show_only_address_forwards_to_the_unified_search(self):
        response = self.client.get(reverse("tv_search"), {"q": "thrones"})
        self.assertRedirects(
            response,
            f"{reverse('search')}?q=thrones",
            fetch_redirect_response=False,
        )


class TmdbRedirectTests(TestCase):
    @patch("tv.services.TMDbConnector")
    def test_a_tmdb_id_ingests_the_show_and_lands_on_its_page(self, connector_cls):
        connector_cls.return_value.get_tv_details.return_value = {
            "id": 555,
            "name": "New Show",
            "seasons": [],
            "external_ids": {},
        }
        response = self.client.get(reverse("tv_tmdb_redirect", args=[555]))
        show = TvShow.objects.get(tmdb_id=555)
        self.assertRedirects(response, show.get_absolute_url())
