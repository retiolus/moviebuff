"""What a viewing says about episodes nobody ticked off one by one.

A series logged from a list that knew nothing about episodes ticks none of them.
Reading that as "none seen" put a bare "0 of 4" under a Watched badge and a
nudge about four episodes that had aired long before the viewing.
"""

import datetime

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch
from tv.selectors import new_episodes_for, progress_state, season_progress, show_progress
from tv.services import set_watched

WATCHED_ON = datetime.datetime(2025, 4, 6, tzinfo=datetime.UTC)


class ProgressAfterAViewingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=249042, title="Adolescence")
        cls.season = TvSeason.objects.create(
            show=cls.show,
            season_number=1,
            name="Limited Series",
            episode_count=4,
            air_date=datetime.date(2025, 3, 13),
        )

    def setUp(self):
        self.client.force_login(self.user)

    def mark(self, when=WATCHED_ON):
        set_watched(self.user, self.show, watched_date=when, rating=3.5)

    def test_a_show_marked_watched_reads_as_watched_through(self):
        # Nothing was ticked, because nothing said which episodes. The viewing did.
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

    def test_a_season_that_aired_after_the_viewing_is_still_a_reason_to_catch_up(self):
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

    def air_weekly(self, *days_from_today):
        today = timezone.localdate()
        for number, day in enumerate(days_from_today, start=1):
            TvEpisode.objects.create(
                season=self.season,
                episode_number=number,
                air_date=today + datetime.timedelta(days=day),
            )

    def test_a_run_still_airing_is_not_claimed_to_its_end(self):
        # Episodes catalogued, half of them out: a viewing logged today speaks for
        # what has aired, and what has not aired is nothing to be short of.
        self.air_weekly(-14, -7, 7, 14)
        self.mark(timezone.now())

        self.assertEqual(show_progress(self.user, self.show), (2, 2))
        self.assertEqual(season_progress(self.user, self.season), (2, 2))

    def test_a_season_page_catches_up_on_what_aired_since_the_show_was_marked(self):
        self.air_weekly(-14, -7, -1, 7)
        self.mark(timezone.now() - datetime.timedelta(days=3))

        self.assertEqual(season_progress(self.user, self.season), (2, 3))
        self.assertEqual(new_episodes_for(self.user, self.season), 1)
        response = self.client.get(self.season.get_absolute_url())
        self.assertContains(response, "2 of 3 episodes")
        self.assertContains(response, "1 new episode since")

    def test_a_show_nobody_marked_still_counts_only_what_was_ticked(self):
        episode = TvEpisode.objects.create(season=self.season, episode_number=1)
        set_watched(self.user, episode, watched_date=WATCHED_ON)

        self.assertEqual(show_progress(self.user, self.show), (1, 4))

    def test_a_visitor_is_shown_no_progress_of_their_own(self):
        self.mark()
        self.assertEqual(show_progress(AnonymousUser(), self.show), (0, 4))

    def test_the_history_lists_the_viewing_and_offers_the_standing_back(self):
        # Marking it watched files a viewing and, with it, a progress standing. The
        # history offers each back on its own: the viewing through its own delete,
        # the standing through the progress route the shelf column was split into.
        self.mark()

        response = self.client.get(self.show.get_absolute_url())

        self.assertContains(response, "History")
        self.assertContains(response, reverse("tv_delete_watch", args=[TvWatch.objects.get().id]))
        self.assertContains(response, reverse("tv_clear_progress", args=["show", self.show.id]))


class AViewingThatCameWithAPickerTests(TestCase):
    """What a viewing says when the same save named the episodes it stands for.

    The bar on a long-running series read four hundred of four hundred the moment
    a member saved the picker with its first thirteen seasons ticked: the viewing
    that goes out to the peers was being read as a claim on everything that had
    aired, over a card that still said "under way" and a season list showing nine
    seasons with nothing seen in them.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("bob", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1433, title="American Dad!")

    def setUp(self):
        self.seen = self.season(1)
        self.unseen = self.season(2)
        self.client.force_login(self.user)

    def season(self, number):
        season = TvSeason.objects.create(
            show=self.show,
            season_number=number,
            episode_count=3,
            air_date=datetime.date(2004 + number, 9, 1),
        )
        for episode_number in (1, 2, 3):
            TvEpisode.objects.create(
                season=season,
                episode_number=episode_number,
                air_date=datetime.date(2004 + number, 9, episode_number),
            )
        return season

    def mark_the_boxes_ticked(self, episodes):
        set_watched(self.user, self.show, episodes_watched=list(episodes))

    def test_a_series_counts_the_boxes_and_not_the_whole_run(self):
        self.mark_the_boxes_ticked(self.seen.episodes.all())

        self.assertEqual(show_progress(self.user, self.show), (3, 6))

    def test_the_standing_underneath_stays_under_way(self):
        self.mark_the_boxes_ticked(self.seen.episodes.all())

        self.assertEqual(progress_state(self.user, self.show), TvProgress.WATCHING)

    def test_nobody_is_behind_on_a_series_they_have_not_finished(self):
        # The nudge counts what aired since a member said they were done. Somebody
        # halfway through is not late for the other half; the bar says where they
        # are, and saying it twice over would only contradict itself.
        self.mark_the_boxes_ticked(self.seen.episodes.all())

        self.assertEqual(new_episodes_for(self.user, self.show), 0)

    def test_the_page_reads_the_bar_the_same_way(self):
        self.mark_the_boxes_ticked(self.seen.episodes.all())

        body = self.client.get(self.show.get_absolute_url()).content.decode()

        self.assertIn("3 of 6 episodes", body)
        self.assertNotIn("6 of 6 episodes", body)
        self.assertNotIn("new episodes since you marked", body)

    def test_the_last_boxes_ticked_finish_it_after_all(self):
        self.mark_the_boxes_ticked(self.seen.episodes.all())

        self.mark_the_boxes_ticked(TvEpisode.objects.filter(season__show=self.show))

        self.assertEqual(show_progress(self.user, self.show), (6, 6))
        self.assertEqual(progress_state(self.user, self.show), TvProgress.WATCHED)

    def test_a_season_counts_its_own_boxes_too(self):
        set_watched(self.user, self.seen, episodes_watched=list(self.seen.episodes.all()[:2]))

        self.assertEqual(season_progress(self.user, self.seen), (2, 3))
