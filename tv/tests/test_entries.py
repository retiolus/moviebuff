"""The series door: where every entry came from, and what a member took back."""

import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from moviebuff.viewing_dates import read_date
from moviebuff.viewings import SOURCE_MANUAL
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchlist, TvWatchRemoval
from tv.services.viewings import set_watched


class SeriesFixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        aired = timezone.localdate() - datetime.timedelta(days=60)
        cls.show = TvShow.objects.create(tmdb_id=1, title="Severance", first_air_date=aired)
        cls.season = TvSeason.objects.create(
            show=cls.show, season_number=1, episode_count=2, air_date=aired
        )
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n, air_date=aired)
            for n in (1, 2)
        ]
        cls.day = timezone.now() - datetime.timedelta(days=3)

    def setUp(self):
        self.client.force_login(self.user)

    def removed_episodes(self):
        return sorted(
            TvWatchRemoval.objects.filter(user=self.user, episode__isnull=False).values_list(
                "episode_id", flat=True
            )
        )


class RemovedViewingsLeaveATraceTests(SeriesFixture):
    def test_deleting_a_viewing_from_the_history_is_remembered(self):
        watch = TvWatch.objects.create(
            user=self.user, episode=self.episodes[0], watched_date=self.day
        )

        self.client.post(reverse("tv_delete_watch", args=[watch.id]))

        trace = TvWatchRemoval.objects.get(user=self.user)
        self.assertEqual(
            (trace.episode, trace.watched_date, trace.source),
            (self.episodes[0], self.day, SOURCE_MANUAL),
        )

    def test_an_episode_cleared_in_the_picker_is_remembered(self):
        set_watched(self.user, self.season, episodes_watched=self.episodes, watched_date=self.day)

        self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.id]),
            {
                "watched_date": timezone.localdate(self.day).isoformat(),
                "episode": [self.episodes[0].id],
            },
        )

        self.assertEqual(self.removed_episodes(), [self.episodes[1].pk])

    def test_unmarking_a_season_remembers_it_and_each_episode_it_swept(self):
        set_watched(self.user, self.season, episodes_watched=self.episodes, watched_date=self.day)

        self.client.post(reverse("tv_unmark_watched", args=["season", self.season.id]))

        self.assertTrue(TvWatchRemoval.objects.filter(user=self.user, season=self.season).exists())
        self.assertEqual(self.removed_episodes(), [episode.pk for episode in self.episodes])

    def test_taking_an_episode_off_with_its_eye_is_remembered(self):
        self.client.post(reverse("tv_quick_watch", args=["episode", self.episodes[0].id]))

        self.client.post(reverse("tv_unmark_watched", args=["episode", self.episodes[0].id]))

        self.assertEqual(self.removed_episodes(), [self.episodes[0].pk])


class ProvenanceTests(SeriesFixture):
    def test_a_series_put_on_the_watchlist_here_says_so(self):
        self.client.post(reverse("tv_watchlist_add", args=["show", self.show.id]))

        self.assertEqual(TvWatchlist.objects.get(user=self.user).source, SOURCE_MANUAL)

    def test_a_standing_set_here_says_so(self):
        self.client.post(
            reverse("tv_set_progress", args=["show", self.show.id]), {"state": "watching"}
        )

        self.assertEqual(
            TvProgress.objects.get(user=self.user, show=self.show).source, SOURCE_MANUAL
        )


class OneGradePerTitleTests(SeriesFixture):
    def test_a_rewatch_is_edited_for_its_date_and_audience_alone(self):
        first = TvWatch.objects.create(
            user=self.user, episode=self.episodes[0], watched_date=self.day, rating=3.7
        )
        rewatch = TvWatch.objects.create(
            user=self.user, episode=self.episodes[0], watched_date=timezone.now()
        )
        address = reverse("tv_edit_watch", args=[rewatch.id])

        page = self.client.get(address)
        self.client.post(
            address,
            {
                "watched_date": timezone.localdate().isoformat(),
                "rating": "4.0",
                "review": "Better again.",
                "visibility": "followers",
            },
        )

        self.assertContains(page, "Edit your log")
        self.assertNotContains(page, 'name="rating"')
        first.refresh_from_db()
        rewatch.refresh_from_db()
        self.assertEqual((first.rating, first.review), (3.7, ""))
        self.assertEqual((rewatch.rating, rewatch.review), (None, ""))
        self.assertEqual(rewatch.visibility, "followers")

    def test_a_grade_that_cannot_be_moved_leaves_the_rewatch_as_it_was(self):
        first = TvWatch.objects.create(
            user=self.user, episode=self.episodes[0], watched_date=self.day
        )
        rewatch = TvWatch.objects.create(
            user=self.user, episode=self.episodes[0], watched_date=timezone.now()
        )
        kept = rewatch.watched_date

        with (
            mock.patch("tv.services.entries.regrade", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.client.post(
                reverse("tv_edit_watch", args=[rewatch.id]),
                {
                    "watched_date": timezone.localdate(self.day).isoformat(),
                    "rating": "4.0",
                    "review": "",
                },
            )

        rewatch.refresh_from_db()
        self.assertEqual(rewatch.watched_date, kept)
        self.assertIsNone(first.rating)

    def test_the_picker_reopens_the_first_viewing(self):
        TvWatch.objects.create(user=self.user, season=self.season, watched_date=self.day)
        TvWatch.objects.create(user=self.user, season=self.season, watched_date=timezone.now())

        form = self.client.get(reverse("tv_mark_watched", args=["season", self.season.id])).context[
            "form"
        ]

        day, _precision = read_date(form.initial["watched_date"], order=form.date_order)
        self.assertEqual(day, timezone.localdate(self.day))
