"""What a series entry publishes, by the rules a member's posts follow.

An evening is the episodes ticked today, three hours apart at most by the clock,
and an episode of another day never joins one. A standing's old posts stay, but a
"Watching" overtaken within the hour by "Dropped" or by the series finished was a
false start and goes. Leaving a shelf is said once, only about a post that stands.
An episode graded in an evening stays in it, and its grade is a post of its own.
"""

import datetime

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity
from moviebuff.shelf_rows import CORRECTION_WINDOW, asks_before_retracting
from moviebuff.viewing_dates import Precision
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchSession
from tv.services.entries import catch_up, log_viewing, mark_watched, set_standing, tick
from tv.services.progress import set_progress
from tv.services.removals import remove_viewing, unmark_watched
from tv.services.viewings import set_watched, tick_in_a_run

AN_HOUR_AND_MORE = CORRECTION_WINDOW + datetime.timedelta(minutes=5)


def aged(*rows):
    """Make each row, and the post it carries, older than the correction window."""
    old = timezone.now() - AN_HOUR_AND_MORE
    for row in rows:
        type(row)._base_manager.filter(pk=row.pk).update(
            **{column: old for column in ("created_at", "opened_at") if hasattr(row, column)}
        )
        if row.activity_id:
            FediActivity.objects.filter(pk=row.activity_id).update(created_at=old)
        row.refresh_from_db()


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class SeriesPublicationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Weekly")
        aired = timezone.localdate() - datetime.timedelta(days=60)
        cls.season = TvSeason.objects.create(
            show=cls.show, season_number=1, episode_count=3, air_date=aired
        )
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n, air_date=aired)
            for n in (1, 2, 3)
        ]

    def evening(self, **filters):
        return TvWatchSession.objects.get(user=self.user, **filters)

    def tick(self, episode):
        return tick(self.user, episode)

    # --- Evenings ----------------------------------------------------------------

    def test_a_catch_up_of_another_day_never_joins_the_open_evening(self):
        self.tick(self.episodes[0])
        evening = self.evening()
        said = evening.activity.payload["object"]["content"]

        catch_up(
            self.user,
            [self.episodes[1]],
            watched_date=timezone.now() - datetime.timedelta(days=40),
        )

        evening.refresh_from_db()
        self.assertEqual(evening.activity.payload["object"]["content"], said)
        self.assertEqual(evening.ticks.count(), 1)
        other = TvWatch.objects.get(user=self.user, episode=self.episodes[1]).session
        self.assertNotEqual(other.pk, evening.pk)
        self.assertIsNotNone(other.closed_at)
        self.assertTrue(other.activity.backfilled)

    def test_an_evening_is_closed_three_hours_after_its_last_episode_by_the_clock(self):
        self.tick(self.episodes[0])
        TvWatchSession.objects.filter(user=self.user).update(
            last_tick_at=timezone.now() - datetime.timedelta(hours=4)
        )
        earlier_today = max(
            timezone.now() - datetime.timedelta(hours=2),
            timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0),
        )

        with transaction.atomic():
            tick_in_a_run(self.user, self.episodes[1], earlier_today)

        self.assertEqual(TvWatchSession.objects.filter(user=self.user).count(), 2)

    def test_an_episode_taken_back_after_the_hour_is_written_out_of_its_evening(self):
        for episode in self.episodes:
            self.tick(episode)
        evening = self.evening()
        self.assertEqual(evening.activity.payload["object"]["watchState"], "complete")
        last = TvWatch.objects.get(user=self.user, episode=self.episodes[2])
        aged(evening, last)

        with self.captureOnCommitCallbacks(execute=True):
            remove_viewing(last)

        evening.refresh_from_db()
        self.assertEqual(evening.activity.payload["object"]["watchState"], "progress")
        self.assertIn("S01E01–E02", evening.activity.payload["object"]["content"])
        self.assertFalse(FediActivity.objects.filter(type="Remove").exists())

    def test_an_evening_s_hour_runs_from_its_last_episode(self):
        self.tick(self.episodes[0])
        evening = self.evening()
        first = TvWatch.objects.get(user=self.user, episode=self.episodes[0])
        aged(evening, first)
        self.tick(self.episodes[1])
        published = self.evening().activity

        with self.captureOnCommitCallbacks(execute=True):
            remove_viewing(first)
        with self.captureOnCommitCallbacks(execute=True):
            remove_viewing(TvWatch.objects.get(user=self.user, episode=self.episodes[1]))

        published.refresh_from_db()
        self.assertEqual(published.type, "Delete")

    # --- An episode graded in an evening -----------------------------------------

    def correct(self, watch, **changes):
        before = (watch.watched_date, watch.watched_precision)
        for field, value in changes.items():
            setattr(watch, field, value)
        return log_viewing(self.user, watch, was=before)

    # --- Standings ---------------------------------------------------------------

    def standing(self):
        return TvProgress.objects.get(user=self.user, season=self.season)

    def test_giving_up_soon_after_starting_takes_the_watching_post_down(self):
        set_standing(self.user, self.season, TvProgress.WATCHING)
        watching = self.standing().activity

        set_standing(self.user, self.season, TvProgress.DROPPED)

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Delete")

    def test_giving_up_long_after_starting_keeps_the_watching_post(self):
        set_standing(self.user, self.season, TvProgress.WATCHING)
        watching = self.standing().activity
        aged(self.standing())

        set_standing(self.user, self.season, TvProgress.DROPPED)

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Create")

    def test_finishing_soon_after_starting_takes_the_watching_post_down(self):
        set_standing(self.user, self.season, TvProgress.WATCHING)
        watching = self.standing().activity

        for episode in self.episodes:
            self.tick(episode)

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Delete")

    def test_an_episode_after_giving_up_keeps_the_dropped_post(self):
        set_standing(self.user, self.season, TvProgress.DROPPED)
        dropped = self.standing().activity
        TvProgress.objects.filter(user=self.user).update(
            updated_at=timezone.now() - datetime.timedelta(days=1)
        )

        self.tick(self.episodes[0])

        dropped.refresh_from_db()
        self.assertEqual(dropped.type, "Create")
        self.assertNotEqual(self.standing().state, TvProgress.DROPPED)

    def test_the_hour_runs_from_the_post_and_not_from_a_second_press(self):
        set_standing(self.user, self.season, TvProgress.WATCHING)
        aged(self.standing())

        set_standing(self.user, self.season, TvProgress.WATCHING)

        self.assertTrue(asks_before_retracting(self.standing()))

    # --- Leaving the shelf -------------------------------------------------------

    def marked_by_hand(self):
        set_watched(
            self.user,
            self.season,
            episodes_watched=self.episodes,
            watched_date=timezone.now() - datetime.timedelta(days=2),
            watched_precision=Precision.DAY,
        )
        aged(TvWatch.objects.get(user=self.user, season=self.season))
        # Said by hand as well, so it is the member's own and has no post of its own.
        set_progress(self.user, self.season, TvProgress.WATCHED)
        TvProgress.objects.filter(user=self.user).update(
            created_at=timezone.now() - AN_HOUR_AND_MORE,
            updated_at=timezone.now() - AN_HOUR_AND_MORE,
        )

    def test_unmarking_a_season_says_once_that_it_left_the_shelf(self):
        self.marked_by_hand()

        unmark_watched(self.user, self.season)

        self.assertEqual(FediActivity.objects.filter(type="Remove").count(), 1)

    def test_unmarking_a_season_with_its_post_says_nothing_of_the_shelf(self):
        self.marked_by_hand()

        unmark_watched(self.user, self.season, forget=True)

        self.assertFalse(FediActivity.objects.filter(type="Remove").exists())
        self.assertFalse(TvProgress.objects.filter(user=self.user, derived=False).exists())

    # --- Sent or only published --------------------------------------------------

    def test_a_season_of_long_ago_with_a_review_written_is_sent(self):
        mark_watched(
            self.user,
            self.season,
            episodes_watched=self.episodes,
            watched_date=datetime.datetime(2010, 5, 4, tzinfo=datetime.UTC),
            watched_precision=Precision.DAY,
            review="Still the best season.",
        )

        viewing = TvWatch.objects.get(user=self.user, season=self.season)
        self.assertFalse(viewing.activity.backfilled)

    def test_a_review_added_to_a_season_never_sent_sends_it(self):
        mark_watched(
            self.user,
            self.season,
            episodes_watched=self.episodes,
            watched_date=datetime.datetime(2010, 5, 4, tzinfo=datetime.UTC),
            watched_precision=Precision.DAY,
        )
        viewing = TvWatch.objects.get(user=self.user, season=self.season)
        self.assertTrue(viewing.activity.backfilled)

        self.correct(viewing, review="Better than I remembered.")

        viewing.refresh_from_db()
        self.assertFalse(viewing.activity.backfilled)

    def test_a_rating_added_to_a_season_never_sent_stays_unsent(self):
        mark_watched(
            self.user,
            self.season,
            episodes_watched=self.episodes,
            watched_date=datetime.datetime(2010, 5, 4, tzinfo=datetime.UTC),
            watched_precision=Precision.DAY,
        )
        viewing = TvWatch.objects.get(user=self.user, season=self.season)

        self.correct(viewing, rating=4.0)

        viewing.refresh_from_db()
        self.assertTrue(viewing.activity.backfilled)

    # --- Rewatching --------------------------------------------------------------
