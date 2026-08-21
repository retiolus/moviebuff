"""What a mark says about episodes nobody ticked off one by one.

A series logged from a list that knew nothing about episodes ticks none of them.
Reading that as "none seen" put a bare "0 of 4" under a Watched badge and a
nudge about four episodes that had aired long before the mark.
"""

import datetime

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.selectors import new_episodes_for, show_progress
from tv.services import set_watched

MARK = datetime.datetime(2025, 4, 6, tzinfo=datetime.UTC)


class ProgressAfterAMarkTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.client.force_login(self.user)
        self.show = TvShow.objects.create(tmdb_id=249042, title="Adolescence")
        self.season = TvSeason.objects.create(
            show=self.show,
            season_number=1,
            name="Limited Series",
            episode_count=4,
            air_date=datetime.date(2025, 3, 13),
        )

    def mark(self, when=MARK):
        set_watched(self.user, self.show, watched_date=when, rating=3.5)

    def test_a_show_marked_watched_reads_as_watched_through(self):
        # Nothing was ticked, because nothing said which episodes. The mark did.
        self.mark()
        self.assertEqual(show_progress(self.user, self.show), (4, 4))

    def test_nothing_aired_since_so_there_is_nothing_to_catch_up_on(self):
        self.mark()
        self.assertEqual(new_episodes_for(self.user, self.show), 0)

    def test_the_card_says_watched_without_a_bar_that_contradicts_it(self):
        self.mark()

        body = self.client.get(self.show.get_absolute_url()).content.decode()

        self.assertIn("state-watched", body)
        self.assertNotIn("0 of 4 episodes", body)
        self.assertNotIn("new episodes since you marked", body)

    def test_a_season_that_aired_after_the_mark_is_still_a_reason_to_catch_up(self):
        self.mark()
        TvSeason.objects.create(
            show=self.show,
            season_number=2,
            episode_count=3,
            air_date=timezone.localdate() - datetime.timedelta(days=1),
        )

        self.assertEqual(show_progress(self.user, self.show), (4, 7))
        self.assertEqual(new_episodes_for(self.user, self.show), 3)
        self.assertContains(self.client.get(self.show.get_absolute_url()), "3 new episodes")

    def test_a_season_still_to_air_is_not_something_to_be_behind_on(self):
        self.mark()
        TvSeason.objects.create(
            show=self.show,
            season_number=2,
            episode_count=3,
            air_date=timezone.localdate() + datetime.timedelta(days=30),
        )

        self.assertEqual(new_episodes_for(self.user, self.show), 0)

    def test_a_run_still_airing_is_not_claimed_to_its_end(self):
        # Episodes catalogued, half of them out: a mark made today speaks for
        # what has aired, not for what the schedule promises.
        today = timezone.localdate()
        for number, day in enumerate([-14, -7, 7, 14], start=1):
            TvEpisode.objects.create(
                season=self.season,
                episode_number=number,
                air_date=today + datetime.timedelta(days=day),
            )
        self.mark(timezone.now())

        self.assertEqual(show_progress(self.user, self.show), (2, 4))

    def test_a_show_nobody_marked_still_counts_only_what_was_ticked(self):
        episode = TvEpisode.objects.create(season=self.season, episode_number=1)
        set_watched(self.user, episode, watched_date=MARK)

        self.assertEqual(show_progress(self.user, self.show), (1, 4))

    def test_a_visitor_is_shown_no_progress_of_their_own(self):
        self.mark()
        self.assertEqual(show_progress(AnonymousUser(), self.show), (0, 4))

    def test_the_history_lists_the_mark_and_offers_the_standing_back(self):
        # The mark files a viewing and, with it, a progress standing. The history
        # offers each back on its own: the viewing through its own delete, the
        # standing through the progress route the shelf column was split into.
        self.mark()

        response = self.client.get(self.show.get_absolute_url())

        self.assertContains(response, "History")
        self.assertContains(response, reverse("tv_delete_watch", args=[TvWatch.objects.get().id]))
        self.assertContains(response, reverse("tv_clear_progress", args=["show", self.show.id]))
