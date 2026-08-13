"""The watched picker writes what it is told and cleans up what it takes back."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.selectors import shelf_state


class MarkWatchedViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.client.force_login(self.user)
        self.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        self.season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=2
        )
        self.e1 = TvEpisode.objects.create(season=self.season, episode_number=1)
        self.e2 = TvEpisode.objects.create(season=self.season, episode_number=2)

    def _mark_season(self, episodes):
        return self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.id]),
            {"watched_date": "2026-08-13", "episode": [e.id for e in episodes]},
        )

    def _watched_episode_ids(self):
        return set(
            TvWatch.objects.filter(user=self.user, episode__isnull=False).values_list(
                "episode_id", flat=True
            )
        )

    def test_marking_a_season_ticks_the_checked_episodes(self):
        response = self._mark_season([self.e1, self.e2])
        self.assertRedirects(response, self.season.get_absolute_url())
        self.assertEqual(self._watched_episode_ids(), {self.e1.id, self.e2.id})
        self.assertEqual(shelf_state(self.user, self.season), "watched")

    def test_clearing_an_episode_on_re_open_drops_its_tick(self):
        self._mark_season([self.e1, self.e2])
        self._mark_season([self.e1])
        self.assertEqual(self._watched_episode_ids(), {self.e1.id})

    def test_marking_a_show_ticks_its_checked_seasons_only(self):
        specials = TvSeason.objects.create(
            show=self.show, season_number=0, episode_count=1
        )
        special_episode = TvEpisode.objects.create(season=specials, episode_number=1)
        response = self.client.post(
            reverse("tv_mark_watched", args=["show", self.show.id]),
            {"watched_date": "2026-08-13", "season": ["1"]},  # specials left out
        )
        self.assertRedirects(response, self.show.get_absolute_url())
        self.assertEqual(self._watched_episode_ids(), {self.e1.id, self.e2.id})
        self.assertFalse(
            TvWatch.objects.filter(user=self.user, episode=special_episode).exists()
        )
        self.assertEqual(shelf_state(self.user, self.show), "watched")

    def test_unmarking_removes_the_mark_and_its_ticks(self):
        self._mark_season([self.e1, self.e2])
        response = self.client.post(
            reverse("tv_unmark_watched", args=["season", self.season.id])
        )
        self.assertRedirects(response, self.season.get_absolute_url())
        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())
        self.assertIsNone(shelf_state(self.user, self.season))

    def test_the_fallback_page_renders_the_picker(self):
        response = self.client.get(
            reverse("tv_mark_watched", args=["season", self.season.id])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'type="checkbox"')
        self.assertContains(response, 'name="episode"')

    def test_marking_requires_login(self):
        self.client.logout()
        response = self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.id]),
            {"watched_date": "2026-08-13", "episode": [self.e1.id]},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())
