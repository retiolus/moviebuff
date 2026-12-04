"""Where a member picks each series up again."""

import datetime
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch
from tv.next_up import next_up, season_to_read, still_to_watch
from tv.selectors import episodes_to_catch_up
from users.models import get_or_create_profile


def _days(n):
    return timezone.localdate() + datetime.timedelta(days=n)


class NextUpTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Weekly")
        cls.one = TvSeason.objects.create(
            show=cls.show, season_number=1, episode_count=4, air_date=_days(-400)
        )
        cls.two = TvSeason.objects.create(
            show=cls.show, season_number=2, episode_count=4, air_date=_days(-20)
        )
        cls.s1 = [
            TvEpisode.objects.create(season=cls.one, episode_number=n, air_date=_days(-400 + n))
            for n in range(1, 5)
        ]
        # The last one is still to come.
        cls.s2 = [
            TvEpisode.objects.create(season=cls.two, episode_number=n, air_date=_days(-27 + 7 * n))
            for n in range(1, 5)
        ]

    def tick(self, *episodes):
        for episode in episodes:
            TvWatch.objects.create(user=self.user, episode=episode, watched_date=timezone.now())

    def count_specials(self):
        profile = get_or_create_profile(self.user)
        profile.progress_includes_specials = True
        profile.save()
        # The user row caches its profile.
        self.user.userprofile = profile

    def found(self):
        return next_up(self.user, [self.show.id]).get(self.show.id)

    def test_the_episode_after_the_furthest_seen_not_one_skipped_long_ago(self):
        self.tick(self.s1[0], self.s1[2], self.s1[3], self.s2[0])

        found = self.found()

        self.assertEqual(found.episode, self.s2[1])
        self.assertEqual(found.behind, 2)

    def test_a_gap_comes_back_once_nothing_out_lies_past_the_furthest_seen(self):
        self.tick(self.s1[0], self.s1[2], self.s1[3], *self.s2[:3])

        found = self.found()

        self.assertEqual(found.episode, self.s1[1])
        self.assertEqual(found.behind, 1)

    def test_an_episode_still_to_air_is_never_offered(self):
        # Undated, after one still to air: still to air as well.
        TvEpisode.objects.create(season=self.two, episode_number=5)
        self.tick(*self.s1, *self.s2[:3])

        self.assertIsNone(self.found())

    def test_an_undated_episode_is_out_once_its_season_is_or_the_series_ended(self):
        # (season's day, series' status) → whether its undated episode is offered
        cases = [
            (_days(-5), "Returning Series", True),
            (_days(30), "Returning Series", False),
            (None, "Returning Series", False),
            (None, "Ended", True),
            (None, "Canceled", True),
            (_days(30), "Ended", False),
        ]
        self.tick(*self.s1, *self.s2[:3])
        three = TvSeason.objects.create(show=self.show, season_number=3, episode_count=2)
        first = TvEpisode.objects.create(season=three, episode_number=1)
        for day, status, offered in cases:
            with self.subTest(day=day, status=status):
                TvShow.objects.filter(pk=self.show.pk).update(status=status)
                TvSeason.objects.filter(pk=three.pk).update(air_date=day)

                found = self.found()

                self.assertEqual(found.episode if found else None, first if offered else None)

    def test_a_claim_covers_what_was_out_on_its_day_as_the_catch_up_does(self):
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHED)
        TvWatch.objects.create(
            user=self.user,
            show=self.show,
            watched_date=timezone.now() - datetime.timedelta(days=10),
        )
        three = TvSeason.objects.create(
            show=self.show, season_number=3, episode_count=2, air_date=_days(-2)
        )
        first = TvEpisode.objects.create(season=three, episode_number=1, air_date=_days(-2))
        undated = TvEpisode.objects.create(season=three, episode_number=2)

        listed = still_to_watch(self.user, self.show)

        self.assertEqual(listed, [self.s2[2], first, undated])
        self.assertEqual(episodes_to_catch_up(self.user, self.show), listed)

    def test_a_season_watched_whole_speaks_for_its_episodes(self):
        TvProgress.objects.create(user=self.user, season=self.one, state=TvProgress.WATCHED)
        TvWatch.objects.create(user=self.user, season=self.one, watched_date=timezone.now())

        self.assertEqual(self.found().episode, self.s2[0])

    def test_a_season_watched_before_its_last_episode_aired_leaves_that_one_out(self):
        TvProgress.objects.create(user=self.user, season=self.one, state=TvProgress.WATCHED)
        TvWatch.objects.create(
            user=self.user,
            season=self.one,
            watched_date=timezone.now() - datetime.timedelta(days=398),
        )

        self.assertEqual(self.found().episode, self.s1[2])

    def test_a_season_watched_is_read_on_its_day_where_it_was_dated(self):
        TvProgress.objects.create(user=self.user, season=self.one, state=TvProgress.WATCHED)
        # Already the third episode's day in Tokyo, still the day before in Paris.
        dated = datetime.datetime.combine(_days(-397), datetime.time(5), ZoneInfo("Asia/Tokyo"))
        TvWatch.objects.create(
            user=self.user, season=self.one, watched_date=dated, watched_zone="Asia/Tokyo"
        )

        with timezone.override("Europe/Paris"):
            self.assertEqual(self.found().episode, self.s1[3])

    def test_a_season_never_opened_stands_in_for_its_episodes(self):
        three = TvSeason.objects.create(
            show=self.show, season_number=3, episode_count=6, air_date=_days(-30)
        )
        self.tick(*self.s1, *self.s2[:3])

        found = self.found()

        self.assertIsNone(found.episode)
        self.assertEqual(found.season, three)
        self.assertEqual(found.behind, 6)

    def test_the_count_stops_at_the_first_season_never_opened(self):
        TvSeason.objects.create(
            show=self.show, season_number=3, episode_count=6, air_date=_days(-30)
        )
        TvSeason.objects.create(
            show=self.show, season_number=4, episode_count=8, air_date=_days(-9)
        )
        self.tick(*self.s1, *self.s2[:2])

        found = self.found()

        self.assertEqual(found.episode, self.s2[2])
        self.assertEqual(found.behind, 7)
        self.assertEqual(still_to_watch(self.user, self.show), [self.s2[2]])
        self.assertEqual(season_to_read(self.user, self.show).season_number, 3)

    def test_the_specials_only_when_the_member_counts_them(self):
        specials = TvSeason.objects.create(
            show=self.show, season_number=0, episode_count=1, air_date=_days(-300)
        )
        special = TvEpisode.objects.create(season=specials, episode_number=1, air_date=_days(-300))
        self.tick(*self.s1, *self.s2[:3])
        self.assertIsNone(self.found())

        self.count_specials()

        self.assertEqual(self.found().episode, special)

    def test_a_series_not_started_starts_at_its_first_episode_not_its_specials(self):
        specials = TvSeason.objects.create(
            show=self.show, season_number=0, episode_count=1, air_date=_days(-500)
        )
        TvEpisode.objects.create(season=specials, episode_number=1, air_date=_days(-500))
        self.count_specials()

        self.assertEqual(self.found().episode, self.s1[0])

    def test_a_special_seen_says_nothing_about_how_far_into_the_run(self):
        specials = TvSeason.objects.create(
            show=self.show, season_number=0, episode_count=1, air_date=_days(-500)
        )
        special = TvEpisode.objects.create(season=specials, episode_number=1, air_date=_days(-500))
        self.count_specials()
        self.tick(self.s1[0], self.s1[2], special)

        self.assertEqual(self.found().episode, self.s1[3])

    def test_another_members_ticks_say_nothing_about_this_one(self):
        bob = get_user_model().objects.create_user("bob", password="pwd")
        TvWatch.objects.create(user=bob, episode=self.s1[0], watched_date=timezone.now())

        self.assertEqual(self.found().episode, self.s1[0])

    def test_what_is_left_is_listed_from_the_next_one_on(self):
        self.tick(self.s1[0], self.s1[2])

        listed = still_to_watch(self.user, self.show)

        self.assertEqual(listed, [self.s1[3], *self.s2[:3]])
