"""Nothing the catalogue has not released can be marked watched."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from moviebuff.viewings import EARLY_SCREENINGS
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.selectors import season_progress
from tv.services.viewings import has_aired


class HasAiredTests(TestCase):
    """The one predicate the pages and the views both read."""

    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.show = TvShow.objects.create(tmdb_id=1, title="Severance")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)

    def _episode(self, air_date):
        return TvEpisode.objects.create(
            season=self.season, episode_number=1, tmdb_episode_id=10, air_date=air_date
        )

    def test_an_episode_dated_ahead_of_today_has_not_aired(self):
        self.assertFalse(has_aired(self._episode(self.today + timedelta(days=42))))

    def test_an_episode_dated_today_has_aired(self):
        # The day it goes out, it has gone out. Anything else would refuse a viewing
        # for the whole of the evening somebody actually watched it.
        self.assertTrue(has_aired(self._episode(self.today)))

    def test_an_episode_with_no_air_date_is_out_with_its_season(self):
        # (season's day, series' status, the episode before) → whether the undated one is out
        before = self.today - timedelta(days=3)
        ahead = self.today + timedelta(days=3)
        cases = [
            (before, "Returning Series", None, True),
            (ahead, "Returning Series", None, False),
            (None, "Returning Series", None, False),
            (None, "Ended", None, True),
            (None, "", None, True),
            (before, "Returning Series", ahead, False),
        ]
        for tmdb_id, (season_day, status, first_day, out) in enumerate(cases, start=100):
            with self.subTest(season_day=season_day, status=status, first_day=first_day):
                show = TvShow.objects.create(tmdb_id=tmdb_id, title="The Pitt", status=status)
                season = TvSeason.objects.create(show=show, season_number=3, air_date=season_day)
                TvEpisode.objects.create(season=season, episode_number=1, air_date=first_day)
                undated = TvEpisode.objects.create(season=season, episode_number=2)

                self.assertEqual(has_aired(undated), out)

    def test_a_season_and_a_show_are_read_on_their_own_dates(self):
        ahead = self.today + timedelta(days=10)
        behind = self.today - timedelta(days=10)
        self.assertFalse(has_aired(TvSeason(show=self.show, season_number=2, air_date=ahead)))
        self.assertTrue(has_aired(TvSeason(show=self.show, season_number=3, air_date=behind)))
        self.assertFalse(has_aired(TvShow(tmdb_id=2, first_air_date=ahead)))
        self.assertTrue(has_aired(TvShow(tmdb_id=3, first_air_date=behind)))

    def test_a_series_that_premiered_is_out_whatever_it_has_coming(self):
        show = TvShow.objects.create(
            tmdb_id=4,
            title="Doctor Who",
            first_air_date=self.today - timedelta(days=5000),
            next_air_date=self.today + timedelta(days=30),
        )
        self.assertTrue(has_aired(show))


class TheViewsRefuseTests(TestCase):
    """A POST that arrives anyway is turned away, and nothing is written."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        today = timezone.localdate()
        cls.show = TvShow.objects.create(
            tmdb_id=1, title="Severance", first_air_date=today - timedelta(days=900)
        )
        cls.season = TvSeason.objects.create(
            show=cls.show, season_number=1, air_date=today - timedelta(days=900)
        )
        cls.aired = TvEpisode.objects.create(
            season=cls.season,
            episode_number=1,
            tmdb_episode_id=10,
            air_date=today - timedelta(days=800),
        )
        cls.unaired = TvEpisode.objects.create(
            season=cls.season,
            episode_number=49,
            tmdb_episode_id=49,
            air_date=today + EARLY_SCREENINGS + timedelta(days=1),
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_a_one_tap_tick_on_an_unaired_episode_writes_nothing(self):
        response = self.client.post(
            reverse("tv_quick_watch", args=["episode", self.unaired.id]), follow=True
        )

        self.assertFalse(TvWatch.objects.filter(episode=self.unaired).exists())
        self.assertContains(response, "not out yet")

    def test_the_same_tick_on_an_aired_episode_still_works(self):
        self.client.post(reverse("tv_quick_watch", args=["episode", self.aired.id]))

        self.assertTrue(TvWatch.objects.filter(episode=self.aired).exists())

    def test_the_log_form_is_refused_on_an_unaired_episode(self):
        response = self.client.get(reverse("tv_log", args=["episode", self.unaired.id]))

        self.assertRedirects(response, self.unaired.get_absolute_url())

    def test_the_picker_is_refused_on_an_unaired_episode(self):
        response = self.client.post(
            reverse("tv_mark_watched", args=["episode", self.unaired.id]),
            {"watched_date": timezone.localdate().isoformat(), "rating": "", "review": ""},
        )

        self.assertRedirects(response, self.unaired.get_absolute_url())
        self.assertFalse(TvWatch.objects.filter(episode=self.unaired).exists())

    def test_a_season_that_has_not_started_is_refused_whole(self):
        # The sentence is the same one a level up: a season announced for October
        # is no more watchable in August than the episodes inside it.
        coming = TvSeason.objects.create(
            show=self.show, season_number=2, air_date=timezone.localdate() + timedelta(days=60)
        )

        response = self.client.post(
            reverse("tv_quick_watch", args=["season", coming.id]), follow=True
        )

        self.assertFalse(TvWatch.objects.filter(season=coming).exists())
        self.assertContains(response, "not out yet")

    def test_a_member_who_already_logged_one_keeps_their_way_back_to_it(self):
        # The broadcaster moved the date; the viewing is already on the books. The
        # picker must still open, or the log could never be corrected or removed.
        TvWatch.objects.create(user=self.user, episode=self.unaired, watched_date=timezone.now())

        response = self.client.get(reverse("tv_mark_watched", args=["episode", self.unaired.id]))

        self.assertEqual(response.status_code, 200)


class ThePagesOfferNothingTests(TestCase):
    """The buttons are gone before anybody has to be refused."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("bob", password="pwd")
        today = timezone.localdate()
        cls.show = TvShow.objects.create(
            tmdb_id=1396, title="Severance", first_air_date=today - timedelta(days=900)
        )
        cls.season = TvSeason.objects.create(
            show=cls.show, season_number=1, air_date=today - timedelta(days=900), episode_count=2
        )
        cls.aired = TvEpisode.objects.create(
            season=cls.season,
            episode_number=1,
            tmdb_episode_id=10,
            air_date=today - timedelta(days=800),
        )
        cls.unaired = TvEpisode.objects.create(
            season=cls.season,
            episode_number=49,
            tmdb_episode_id=49,
            air_date=today + EARLY_SCREENINGS + timedelta(days=1),
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_a_season_page_draws_no_tick_beside_an_episode_still_to_come(self):
        # Undated, after one still to air: still to air as well.
        undated = TvEpisode.objects.create(season=self.season, episode_number=50)

        body = self.client.get(self.season.get_absolute_url()).content.decode()

        offered = reverse("tv_quick_watch", args=["episode", self.aired.id])
        self.assertIn(offered, body)
        for episode in (self.unaired, undated):
            self.assertNotIn(reverse("tv_quick_watch", args=["episode", episode.id]), body)

    def test_an_unaired_episodes_own_page_offers_no_way_to_mark_it(self):
        body = self.client.get(self.unaired.get_absolute_url()).content.decode()

        self.assertNotIn(reverse("tv_quick_watch", args=["episode", self.unaired.id]), body)
        self.assertIn("not out yet", body)

    def test_an_episode_of_the_press_screenings_is_logged_from_its_own_page_alone(self):
        soon = TvEpisode.objects.create(
            season=self.season,
            episode_number=2,
            tmdb_episode_id=11,
            air_date=timezone.localdate() + timedelta(days=7),
        )
        tick = reverse("tv_quick_watch", args=["episode", soon.id])

        season_page = self.client.get(self.season.get_absolute_url()).content.decode()
        own_page = self.client.get(soon.get_absolute_url()).content.decode()
        self.client.post(tick)

        self.assertNotIn(tick, season_page)
        self.assertIn(tick, own_page)
        self.assertTrue(TvWatch.objects.filter(episode=soon).exists())
        # Counted on the day it airs, as the episodes out are.
        self.assertEqual(season_progress(self.user, self.season)[0], 0)

    def test_a_series_still_to_premiere_reads_as_under_way_once_an_episode_is_seen(self):
        soon = timezone.localdate() + timedelta(days=7)
        show = TvShow.objects.create(tmdb_id=1397, title="Pluribus", first_air_date=soon)
        season = TvSeason.objects.create(show=show, season_number=1, air_date=soon)
        episode = TvEpisode.objects.create(
            season=season, episode_number=1, tmdb_episode_id=12, air_date=soon
        )

        self.client.post(reverse("tv_quick_watch", args=["episode", episode.id]))

        self.assertContains(self.client.get(show.get_absolute_url()), "state-watching")

    def test_the_picker_draws_the_unaired_episode_disabled_rather_than_dropping_it(self):
        # Dropped, it would read as though the episode did not exist. Disabled, it
        # is listed, plainly out of reach, and posts nothing.
        body = self.client.get(
            reverse("tv_mark_watched", args=["season", self.season.id])
        ).content.decode()

        self.assertIn(f'value="{self.unaired.pk}"', body)
        row = body.split(f'value="{self.unaired.pk}"', 1)[1].split("</label>", 1)[0]
        self.assertIn("disabled", row)
        self.assertNotIn("checked", row)


class ADateMovedBackTests(TestCase):
    """The broadcaster pushes an episode back after somebody has logged it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("carol", password="pwd")
        today = timezone.localdate()
        cls.show = TvShow.objects.create(
            tmdb_id=1, title="Andor", first_air_date=today - timedelta(days=900)
        )
        cls.season = TvSeason.objects.create(
            show=cls.show, season_number=1, air_date=today - timedelta(days=900)
        )
        cls.slipped = TvEpisode.objects.create(
            season=cls.season,
            episode_number=1,
            tmdb_episode_id=10,
            air_date=today + timedelta(days=7),
        )
        TvWatch.objects.create(user=cls.user, episode=cls.slipped, watched_date=timezone.now())

    def setUp(self):
        self.client.force_login(self.user)

    def test_saving_the_season_picker_does_not_delete_the_viewing(self):
        self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.id]),
            {
                "episode": [str(self.slipped.pk)],
                "watched_date": timezone.localdate().isoformat(),
                "rating": "",
                "review": "",
            },
        )

        self.assertTrue(TvWatch.objects.filter(episode=self.slipped).exists())

    def test_the_picker_leaves_that_box_reachable_and_ticked(self):
        body = self.client.get(
            reverse("tv_mark_watched", args=["season", self.season.id])
        ).content.decode()

        row = body.split(f'value="{self.slipped.pk}"', 1)[1].split("</label>", 1)[0]
        self.assertNotIn("disabled", row)
        self.assertIn("checked", row)


class StandingsNeedARunUnderWayTests(TestCase):
    """ "Watching" and "Dropped" both describe a run, which needs something out."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("dave", password="pwd")
        cls.coming = TvShow.objects.create(
            tmdb_id=7,
            title="The Hunger Games: Sunrise on the Reaping",
            first_air_date=timezone.localdate() + timedelta(days=120),
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_starting_a_series_that_has_not_premiered_is_refused(self):
        from tv.models import TvProgress

        response = self.client.post(
            reverse("tv_set_progress", args=["show", self.coming.id]),
            {"state": TvProgress.WATCHING},
            follow=True,
        )

        self.assertFalse(TvProgress.objects.filter(show=self.coming).exists())
        self.assertContains(response, "not out yet")

    def test_its_page_offers_the_watchlist_and_nothing_else(self):
        body = self.client.get(self.coming.get_absolute_url()).content.decode()

        self.assertIn(reverse("tv_watchlist_add", args=["show", self.coming.id]), body)
        self.assertNotIn(reverse("tv_set_progress", args=["show", self.coming.id]), body)
