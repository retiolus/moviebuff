"""Catching up on what aired since a series was marked watched."""

import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from tv.models import TvEpisode, TvSeason, TvShow, TvWatch, TvWatchSession
from tv.selectors import new_episodes_for, season_progress, show_progress
from tv.services import set_watched


class CatchUpTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Weekly")
        today = timezone.localdate()
        cls.season = TvSeason.objects.create(
            show=cls.show,
            season_number=1,
            episode_count=5,
            air_date=today - datetime.timedelta(days=14),
        )
        cls.episodes = [
            TvEpisode.objects.create(
                season=cls.season,
                episode_number=number,
                air_date=today + datetime.timedelta(days=day),
            )
            for number, day in enumerate([-14, -7, -2, -1, 7], start=1)
        ]
        set_watched(cls.user, cls.show, watched_date=timezone.now() - datetime.timedelta(days=4))
        cls.url = reverse("tv_catch_up", args=["show", cls.show.id])

    def setUp(self):
        self.client.force_login(self.user)

    def post(self, *episodes, **fields):
        data = {
            "watched_date": timezone.localdate().isoformat(),
            "date_order": "ymd",
            "visibility": "public",
            "episode": [episode.id for episode in episodes],
        }
        return self.client.post(self.url, data | fields)

    def test_the_banner_opens_the_catch_up_and_not_the_whole_picker(self):
        body = self.client.get(self.show.get_absolute_url()).content.decode()

        self.assertIn(f'hx-get="{self.url}"', body)
        self.assertIn('id="tv-catch-up-dialog-body"', body)
        self.assertIn("2 of 4 episodes", body)
        self.assertIn("5 episodes", body)

    def test_only_what_aired_since_is_offered_each_ticked(self):
        body = self.client.get(self.url, HTTP_HX_REQUEST="true").content.decode()

        self.assertIn("S01E03", body)
        self.assertIn("S01E04", body)
        self.assertNotIn("S01E02", body)
        self.assertNotIn("S01E05", body)
        self.assertEqual(body.count(" checked"), 2)

    def test_one_of_the_new_episodes_can_be_caught_up_alone(self):
        self.post(self.episodes[2])

        logged = TvWatch.objects.filter(user=self.user, episode__isnull=False)
        self.assertEqual([watch.episode for watch in logged], [self.episodes[2]])
        self.assertEqual(show_progress(self.user, self.show), (3, 4))
        self.assertEqual(new_episodes_for(self.user, self.show), 1)
        # The tick gave the season a count of its own; the series still speaks for it.
        self.assertEqual(season_progress(self.user, self.season), (3, 4))
        self.assertEqual(new_episodes_for(self.user, self.season), 1)

    def test_the_episodes_caught_up_together_are_one_evening(self):
        self.post(self.episodes[2], self.episodes[3], visibility="unlisted")

        session = TvWatchSession.objects.get(user=self.user)
        self.assertEqual(session.ticks.count(), 2)
        self.assertEqual(session.visibility, "unlisted")
        self.assertEqual(new_episodes_for(self.user, self.show), 0)

    def test_an_episode_still_to_air_cannot_be_slipped_in(self):
        self.post(self.episodes[2], self.episodes[4])

        self.assertFalse(TvWatch.objects.filter(episode=self.episodes[4]).exists())

    def test_a_month_is_not_a_day_to_date_an_evening_by(self):
        response = self.post(self.episodes[2], watched_date=timezone.localdate().strftime("%Y-%m"))

        self.assertContains(response, "Give the day you watched them.")
        self.assertFalse(TvWatchSession.objects.exists())

    def test_nothing_ticked_says_so(self):
        response = self.post()

        self.assertContains(response, "Tick the episodes you watched.")
