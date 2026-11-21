"""Migration tv.0029 gives a season or series viewing the episodes it ticked.

A viewing logged in one tap never recorded them, so narrowing who may read it left
its episodes, and the standing counted from them, where they were.
"""

import datetime
import importlib

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase

from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.services.viewings import quick_watch

claim = importlib.import_module("tv.migrations.0029_what_a_series_mark_ticked").claim


class EntriesClaimWhatTheyTickedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        show = TvShow.objects.create(tmdb_id=10, title="Severance")
        cls.season = TvSeason.objects.create(show=show, season_number=1, episode_count=3)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2, 3)
        ]

    def test_a_viewing_logged_in_one_tap_claims_the_episodes_it_ticked(self):
        viewing = quick_watch(self.user, self.season)
        TvWatch.objects.update(swept_by=None)

        claim(apps, None)

        ticks = TvWatch.objects.filter(episode__isnull=False)
        self.assertEqual(set(ticks.values_list("swept_by", flat=True)), {viewing.pk})

    def test_it_leaves_the_ones_ticked_before_it_and_the_ones_somebody_graded(self):
        earlier = quick_watch(self.user, self.episodes[0])
        TvWatch.objects.filter(pk=earlier.pk).update(
            session=None, created_at=earlier.created_at - datetime.timedelta(hours=1)
        )
        quick_watch(self.user, self.season)
        graded = TvWatch.objects.get(episode=self.episodes[1])
        TvWatch.objects.filter(pk=graded.pk).update(rating=4.0)
        TvWatch.objects.update(swept_by=None)

        claim(apps, None)

        claimed = TvWatch.objects.filter(swept_by__isnull=False)
        self.assertEqual(list(claimed.values_list("episode", flat=True)), [self.episodes[2].pk])
