"""Derived progression and the rolled-up member ratings, both display-only reads."""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.selectors import (
    member_rating,
    season_progress,
    show_progress,
    watched_episode_counts,
)

NOW = timezone.now()
EARLIER = NOW - datetime.timedelta(days=1)


class ProgressTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=number)
            for number in range(1, 5)
        ]

    def test_season_progress_counts_distinct_episodes(self):
        TvWatch.objects.create(user=self.user, episode=self.episodes[0], watched_date=NOW)
        TvWatch.objects.create(user=self.user, episode=self.episodes[0], watched_date=EARLIER)
        TvWatch.objects.create(user=self.user, episode=self.episodes[1], watched_date=NOW)
        self.assertEqual(season_progress(self.user, self.season), (2, 4))

    def test_show_progress_sums_across_seasons(self):
        second = TvSeason.objects.create(show=self.show, season_number=2)
        extra = TvEpisode.objects.create(season=second, episode_number=1)
        TvWatch.objects.create(user=self.user, episode=self.episodes[0], watched_date=NOW)
        TvWatch.objects.create(user=self.user, episode=extra, watched_date=NOW)
        self.assertEqual(show_progress(self.user, self.show), (2, 5))

    def test_watched_episode_counts_maps_each_season(self):
        TvWatch.objects.create(user=self.user, episode=self.episodes[0], watched_date=NOW)
        self.assertEqual(watched_episode_counts(self.user, self.show).get(self.season.id), 1)

    def test_season_progress_counts_against_the_declared_total(self):
        # The season holds ten per TMDB; only four rows are catalogued so far.
        TvSeason.objects.filter(pk=self.season.pk).update(episode_count=10)
        self.season.refresh_from_db()
        TvWatch.objects.create(user=self.user, episode=self.episodes[0], watched_date=NOW)
        TvWatch.objects.create(user=self.user, episode=self.episodes[1], watched_date=NOW)
        self.assertEqual(season_progress(self.user, self.season), (2, 10))

    def test_show_progress_counts_declared_episodes_not_just_ingested(self):
        # Season one declares ten (four ingested); a second season declares five
        # with none ingested. A half-browsed show must not read as complete.
        TvSeason.objects.filter(pk=self.season.pk).update(episode_count=10)
        TvSeason.objects.create(show=self.show, season_number=2, episode_count=5)
        for episode in self.episodes:
            TvWatch.objects.create(user=self.user, episode=episode, watched_date=NOW)
        self.assertEqual(show_progress(self.user, self.show), (4, 15))

    def test_specials_are_left_out_of_show_progress_by_default(self):
        specials = TvSeason.objects.create(show=self.show, season_number=0, episode_count=1)
        TvEpisode.objects.create(season=specials, episode_number=1)
        for episode in self.episodes:
            TvWatch.objects.create(user=self.user, episode=episode, watched_date=NOW)
        # Four of four countable episodes: the unwatched special does not hold it back.
        self.assertEqual(show_progress(self.user, self.show), (4, 4))

    def test_a_member_can_count_the_specials(self):
        specials = TvSeason.objects.create(show=self.show, season_number=0, episode_count=1)
        TvEpisode.objects.create(season=specials, episode_number=1)
        profile = self.user.userprofile
        profile.progress_includes_specials = True
        profile.save(update_fields=["progress_includes_specials"])
        for episode in self.episodes:
            TvWatch.objects.create(user=self.user, episode=episode, watched_date=NOW)
        # The special now joins the total, and it is unwatched: four of five.
        self.assertEqual(show_progress(self.user, self.show), (4, 5))


class RatingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a = User.objects.create_user("a", password="pass-for-tests")
        cls.b = User.objects.create_user("b", password="pass-for-tests")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)

    def test_member_rating_averages_the_latest_grade_per_member(self):
        TvWatch.objects.create(user=self.a, episode=self.episode, watched_date=NOW, rating=4.0)
        TvWatch.objects.create(user=self.b, episode=self.episode, watched_date=EARLIER, rating=2.0)
        TvWatch.objects.create(user=self.b, episode=self.episode, watched_date=NOW, rating=5.0)
        average, count = member_rating(self.episode)
        self.assertEqual(count, 2)
        self.assertAlmostEqual(average, 4.5)

    def test_what_a_member_said_of_a_season_outranks_its_episodes(self):
        # This used to average the two into 4.0, which was nobody's opinion. What
        # somebody said *of the season* is what they think of the season; its
        # episodes only stand in when they never said.
        TvWatch.objects.create(user=self.a, season=self.season, watched_date=NOW, rating=3.0)
        TvWatch.objects.create(user=self.a, episode=self.episode, watched_date=NOW, rating=5.0)
        value, graders = member_rating(self.season)
        self.assertEqual(graders, 1)
        self.assertAlmostEqual(value, 3.0)

    def test_a_subject_no_one_rated_has_no_grade(self):
        self.assertEqual(member_rating(self.episode), (None, 0))
