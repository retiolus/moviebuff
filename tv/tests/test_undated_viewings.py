"""A series logged without a day: its episodes carry the same rough date, and nothing is news."""

import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from moviebuff.viewing_dates import Precision
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.selectors import logged_watch, marked_watched_on, subject_history, watched_shows
from tv.services.viewings import set_watched
from users.models import UserProfile


class MarkingASeasonRoughlyTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.client.force_login(self.user)
        self.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        self.season = TvSeason.objects.create(show=self.show, season_number=1, episode_count=2)
        self.episodes = [
            TvEpisode.objects.create(season=self.season, episode_number=number) for number in (1, 2)
        ]

    def mark(self, **data):
        self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.id]),
            {"episode": [episode.id for episode in self.episodes], **data},
        )
        return logged_watch(self.season, self.user)

    def ticks(self):
        return TvWatch.objects.filter(user=self.user, episode__isnull=False)

    def test_a_season_watched_in_a_year_dates_its_episodes_the_same_way(self):
        viewing = self.mark(watched_date="2015")

        self.assertEqual(viewing.watched_precision, Precision.YEAR)
        self.assertEqual(timezone.localdate(viewing.watched_date), datetime.date(2015, 1, 1))
        self.assertEqual(
            set(self.ticks().values_list("watched_precision", flat=True)), {Precision.YEAR}
        )

    def test_a_season_dated_in_figures_is_read_in_the_members_country(self):
        UserProfile.objects.filter(user=self.user).update(country="FR", language="en")

        viewing = self.mark(watched_date="12/03/2015")

        self.assertEqual(timezone.localdate(viewing.watched_date), datetime.date(2015, 3, 12))

    def test_a_season_nobody_dated_leaves_its_episodes_undated(self):
        viewing = self.mark(watched_date="")

        self.assertIsNone(viewing.watched_date)
        self.assertFalse(self.ticks().filter(watched_date__isnull=False).exists())

    def test_marking_a_season_in_the_past_publishes_a_record_not_news(self):
        viewing = self.mark(watched_date="2015")

        self.assertTrue(viewing.activity.backfilled)
        self.assertIn("in 2015.", viewing.activity.payload["object"]["content"])

    def test_a_season_of_the_past_reaches_followers_when_the_member_asks(self):
        viewing = self.mark(watched_date="2015", announce="on")

        self.assertFalse(viewing.activity.backfilled)
        self.assertIn("in 2015.", viewing.activity.payload["object"]["content"])

    def test_an_episode_of_the_past_logged_alone_reaches_followers_when_asked(self):
        self.client.post(
            reverse("tv_log", args=["episode", self.episodes[0].id]),
            {"watched_date": "2015", "review": "Still the best.", "announce": "on"},
        )

        self.assertFalse(logged_watch(self.episodes[0], self.user).activity.backfilled)

    def test_an_episode_ticked_under_a_season_stays_a_record_when_logged_again(self):
        self.mark(watched_date="2015")

        self.client.post(
            reverse("tv_log", args=["episode", self.episodes[0].id]),
            {"watched_date": "2015", "review": "Still the best.", "announce": "on"},
        )
        page = self.client.get(reverse("tv_log", args=["episode", self.episodes[1].id]))

        self.assertTrue(logged_watch(self.episodes[0], self.user).activity.backfilled)
        self.assertNotContains(page, 'name="announce"')

    def test_the_dialog_box_is_labelled_apart_from_the_pages_own_picker(self):
        dialog = self.client.get(
            reverse("tv_mark_watched", args=["episode", self.episodes[0].id]),
            HTTP_HX_REQUEST="true",
        )

        self.assertContains(dialog, 'id="dialog_announce"')
        self.assertContains(dialog, 'for="dialog_announce"')
        self.assertNotContains(dialog, 'id="id_announce"')

    def test_a_season_already_published_stays_a_record_and_is_not_offered_again(self):
        self.mark(watched_date="2015")

        viewing = self.mark(watched_date="2014", announce="on")
        page = self.client.get(reverse("tv_mark_watched", args=["season", self.season.id]))

        self.assertTrue(viewing.activity.backfilled)
        self.assertNotContains(page, 'name="announce"')

    def test_forgetting_the_date_of_a_season_takes_its_episodes_along(self):
        viewing = self.mark(watched_date="2020-05-05")

        self.client.post(reverse("tv_edit_watch", args=[viewing.id]), {"watched_date": ""})

        self.assertFalse(self.ticks().filter(watched_date__isnull=False).exists())
        self.assertEqual(
            set(self.ticks().values_list("watched_precision", flat=True)), {Precision.UNKNOWN}
        )

    def test_the_pages_draw_an_undated_season(self):
        self.mark(watched_date="")

        for page in (self.season, self.episodes[0], self.show):
            with self.subTest(page=page):
                response = self.client.get(page.get_absolute_url())
                self.assertEqual(response.status_code, 200)
        self.assertTrue(subject_history(self.show, self.user))


class DatingASeriesTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        self.season = TvSeason.objects.create(show=self.show, season_number=1, episode_count=1)
        self.episode = TvEpisode.objects.create(season=self.season, episode_number=1)

    def test_a_series_watched_on_no_known_day_is_undated_on_the_shelf(self):
        set_watched(
            self.user,
            self.show,
            episodes_watched=[self.episode],
            watched_precision=Precision.UNKNOWN,
        )

        self.assertEqual(watched_shows(self.user), [(self.show, None)])

    def test_a_year_speaks_for_what_had_aired_by_its_end(self):
        set_watched(
            self.user,
            self.season,
            episodes_watched=[self.episode],
            watched_date=timezone.make_aware(datetime.datetime(2015, 1, 1)),
            watched_precision=Precision.YEAR,
        )

        self.assertEqual(
            timezone.localdate(marked_watched_on(self.user, self.season)),
            datetime.date(2015, 12, 31),
        )
