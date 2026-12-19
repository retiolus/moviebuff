"""What a series entry publishes, by the rules a member's posts follow."""

import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from moviebuff.shelf_rows import CORRECTION_WINDOW, asks_before_retracting
from moviebuff.viewing_dates import Precision
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchSession
from tv.services.entries import catch_up, log_viewing, mark_watched, set_standing, tick
from tv.services.progress import set_progress
from tv.services.removals import remove_viewing, unmark_watched, untick_episodes
from tv.services.runs import settle_watch_session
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

    def pencil(self, episode, **fields):
        self.client.force_login(self.user)
        return self.client.post(
            reverse("tv_mark_watched", args=["episode", episode.id]),
            {
                "watched_date": timezone.localdate().isoformat(),
                "date_order": "ymd",
                "visibility": self.evening().visibility,
                **fields,
            },
        )

    def test_an_episode_logged_from_its_form_today_joins_the_evening(self):
        self.tick(self.episodes[0])

        self.pencil(self.episodes[1])

        second = TvWatch.objects.get(user=self.user, episode=self.episodes[1])
        self.assertEqual(second.session_id, self.evening().pk)
        self.assertIsNone(second.activity_id)
        self.assertIn("S01E01–E02", self.evening().activity.payload["object"]["content"])

    def test_an_episode_rated_from_its_form_today_joins_the_evening_and_posts_its_rating(self):
        self.tick(self.episodes[0])

        self.pencil(self.episodes[1], rating="4.0")

        second = TvWatch.objects.get(user=self.user, episode=self.episodes[1])
        self.assertEqual(second.session_id, self.evening().pk)
        self.assertEqual(second.rating, 4.0)
        self.assertTrue(second.activity.payload["object"]["content"].startswith("<p>Rated "))

    def test_an_old_evening_asks_before_one_of_its_episodes_goes(self):
        self.tick(self.episodes[0])
        evening = self.evening()
        first = TvWatch.objects.get(user=self.user, episode=self.episodes[0])
        aged(evening, first)
        self.client.force_login(self.user)
        url = reverse("tv_unmark_watched", args=["episode", self.episodes[0].id])

        response = self.client.post(url)

        self.assertRedirects(response, url, status_code=303, target_status_code=200)
        self.assertTrue(TvWatch.objects.filter(pk=first.pk).exists())

    def test_deleting_the_last_episode_of_an_old_evening_takes_its_post_down(self):
        self.tick(self.episodes[0])
        evening = self.evening()
        aged(evening, TvWatch.objects.get(user=self.user, episode=self.episodes[0]))
        published = evening.activity
        self.client.force_login(self.user)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("tv_unmark_watched", args=["episode", self.episodes[0].id]),
                {"forget": "1"},
            )

        published.refresh_from_db()
        self.assertEqual(published.type, "Delete")
        self.assertFalse(TvWatchSession.objects.filter(pk=evening.pk).exists())

    def test_keeping_the_post_of_an_old_evening_leaves_it_standing(self):
        self.tick(self.episodes[0])
        evening = self.evening()
        aged(evening, TvWatch.objects.get(user=self.user, episode=self.episodes[0]))
        published = evening.activity
        self.client.force_login(self.user)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("tv_unmark_watched", args=["episode", self.episodes[0].id]),
                {"keep": "1"},
            )

        published.refresh_from_db()
        self.assertEqual(published.type, "Create")

    def test_an_episode_rated_minutes_ago_in_an_old_evening_comes_off_in_one_press(self):
        for episode in self.episodes[:2]:
            self.tick(episode)
        evening = self.evening()
        aged(evening, *TvWatch.objects.filter(user=self.user))
        rated = TvWatch.objects.get(user=self.user, episode=self.episodes[0])
        self.correct(rated, rating=4.0)
        rated.refresh_from_db()
        self.assertIsNotNone(rated.activity_id)
        self.client.force_login(self.user)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("tv_unmark_watched", args=["episode", self.episodes[0].id]))

        self.assertFalse(TvWatch.all_viewings.filter(pk=rated.pk).exists())
        rated.activity.refresh_from_db()
        self.assertEqual(rated.activity.type, "Delete")
        evening.refresh_from_db()
        self.assertNotIn("E01", evening.activity.payload["object"]["content"])

    def test_deleting_the_post_reaches_an_old_evening_its_episode_left(self):
        self.tick(self.episodes[0])
        evening = self.evening()
        watch = TvWatch.objects.get(user=self.user, episode=self.episodes[0])
        # The episode has left its evening, whose post still names it.
        TvWatch.objects.filter(pk=watch.pk).update(session=None)
        aged(evening, watch)

        with self.captureOnCommitCallbacks(execute=True):
            remove_viewing(TvWatch.objects.get(pk=watch.pk), forget=True)

        evening.activity.refresh_from_db()
        self.assertEqual(evening.activity.type, "Delete")

    def test_the_last_viewing_without_a_post_still_tells_of_an_older_one(self):
        self.marked_by_hand()
        posted = TvWatch.objects.get(user=self.user, season=self.season)
        silent = TvWatch.objects.create(
            user=self.user,
            season=self.season,
            watched_date=timezone.now() - datetime.timedelta(days=1),
        )
        aged(silent)
        remove_viewing(posted)
        self.assertFalse(FediActivity.objects.filter(type="Remove").exists())

        remove_viewing(TvWatch.objects.get(pk=silent.pk))

        self.assertEqual(FediActivity.objects.filter(type="Remove").count(), 1)

    def test_a_young_evening_goes_whole_whatever_order_its_episodes_are_read_in(self):
        self.tick(self.episodes[0])
        self.tick(self.episodes[1])
        first = TvWatch.objects.get(user=self.user, episode=self.episodes[0])
        TvWatch.objects.filter(pk=first.pk).update(created_at=timezone.now() - AN_HOUR_AND_MORE)

        with self.captureOnCommitCallbacks(execute=True):
            unmark_watched(self.user, self.season)

        self.assertFalse(TvWatch.all_viewings.filter(user=self.user).exists())

    def test_an_episode_logged_today_by_hand_joins_the_evening_too(self):
        self.tick(self.episodes[0])
        self.client.force_login(self.user)

        self.client.post(
            reverse("tv_log", args=["episode", self.episodes[1].id]),
            {
                "watched_date": timezone.localdate().isoformat(),
                "date_order": "ymd",
                "visibility": self.evening().visibility,
                "rating": "",
                "review": "",
            },
        )

        second = TvWatch.objects.get(user=self.user, episode=self.episodes[1])
        self.assertEqual(second.session_id, self.evening().pk)

    def test_clearing_an_old_evening_s_episode_in_the_picker_asks_and_carries_the_picker(self):
        for episode in self.episodes:
            self.tick(episode)
        aged(self.evening(), *TvWatch.objects.filter(user=self.user))
        self.client.force_login(self.user)
        url = reverse("tv_mark_watched", args=["season", self.season.id])
        picked = {
            "watched_date": timezone.localdate().isoformat(),
            "date_order": "ymd",
            "visibility": "public",
            "episode": [self.episodes[0].id, self.episodes[1].id],
        }

        response = self.client.post(url, picked)

        self.assertTemplateUsed(response, "moviebuff/retract_confirm.html")
        self.assertContains(response, f'name="episode" value="{self.episodes[1].id}"')
        self.assertTrue(TvWatch.objects.filter(episode=self.episodes[2]).exists())
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {**picked, "keep": "1"})
        self.assertFalse(TvWatch.objects.filter(episode=self.episodes[2]).exists())
        self.assertTrue(TvWatch.all_viewings.filter(episode=self.episodes[2]).exists())

    # --- An episode graded in an evening -----------------------------------------

    def correct(self, watch, **changes):
        before = (watch.watched_date, watch.watched_precision)
        for field, value in changes.items():
            setattr(watch, field, value)
        return log_viewing(self.user, watch, was=before)

    def test_an_episode_graded_in_an_evening_stays_in_it_and_posts_its_grade(self):
        self.tick(self.episodes[0])
        self.tick(self.episodes[1])
        second = TvWatch.objects.get(user=self.user, episode=self.episodes[1])

        self.correct(second, rating=4.0)

        second.refresh_from_db()
        self.assertIsNotNone(second.session_id)
        self.assertIn("S01E01–E02", self.evening().activity.payload["object"]["content"])
        own = second.activity.payload["object"]
        self.assertTrue(own["content"].startswith("<p>Rated "), own["content"])
        self.assertEqual(own["tv"]["post"], "rating")

    def test_an_episode_graded_on_a_later_day_reads_as_rated_then_reviewed(self):
        self.client.force_login(self.user)
        two_days_ago = timezone.now() - datetime.timedelta(days=2)
        day = timezone.localdate(two_days_ago).isoformat()
        with mock.patch("django.utils.timezone.now", return_value=two_days_ago):
            self.client.post(
                reverse("tv_log", args=["episode", self.episodes[0].pk]),
                {"watched_date": day, "rating": "", "review": ""},
            )
        edit = reverse("tv_edit_watch", args=[TvWatch.objects.get(user=self.user).pk])
        profile = reverse("actor", args=[self.user.username])

        for fields, said in (
            ({"rating": "4.0", "review": ""}, "rated S01E01"),
            ({"rating": "4.0", "review": "Tense."}, "reviewed S01E01"),
        ):
            with self.subTest(said=said):
                self.client.post(edit, {"watched_date": day, "visibility": "public", **fields})
                self.assertContains(self.client.get(profile), said)

    def test_a_review_on_an_episode_of_an_evening_never_sent_is_sent(self):
        catch_up(
            self.user,
            [self.episodes[0]],
            watched_date=timezone.now() - datetime.timedelta(days=40),
        )
        watch = TvWatch.objects.get(user=self.user, episode=self.episodes[0])

        self.correct(watch, review="The pilot holds up.")

        watch.refresh_from_db()
        self.assertFalse(watch.activity.backfilled)
        self.assertTrue(watch.activity.payload["object"]["content"].startswith("<p>Reviewed "))

    def test_a_rating_on_an_episode_follows_its_evening_s_sending(self):
        catch_up(
            self.user,
            [self.episodes[0]],
            watched_date=timezone.now() - datetime.timedelta(days=40),
        )
        watch = TvWatch.objects.get(user=self.user, episode=self.episodes[0])

        self.correct(watch, rating=3.0)

        watch.refresh_from_db()
        self.assertTrue(watch.activity.backfilled)

    def test_an_episode_moved_to_another_day_leaves_its_evening_with_a_post_of_its_own(self):
        self.tick(self.episodes[0])
        self.tick(self.episodes[1])
        second = TvWatch.objects.get(user=self.user, episode=self.episodes[1])

        self.correct(second, watched_date=timezone.now() - datetime.timedelta(days=5))

        second.refresh_from_db()
        self.assertIsNone(second.session_id)
        self.assertIsNotNone(second.activity_id)
        self.assertNotIn("E02", self.evening().activity.payload["object"]["content"])
        self.assertFalse(second.activity.backfilled)

    # --- Standings ---------------------------------------------------------------

    def standing(self):
        return TvProgress.objects.live().get(user=self.user, season=self.season)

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

    # --- Another audience ---------------------------------------------------------

    def test_the_member_is_told_the_old_post_s_replies_are_gone(self):
        self.marked_by_hand()
        viewing = TvWatch.objects.get(user=self.user, season=self.season)
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("tv_edit_watch", args=[viewing.id]),
            {
                "watched_date": timezone.localdate(viewing.watched_date).isoformat(),
                "rating": "",
                "review": "",
                "visibility": "followers",
            },
            follow=True,
        )

        self.assertContains(response, "replies and reactions to the old post are gone")

    # --- What the reviews found ---------------------------------------------------

    def test_an_import_s_grade_on_an_episode_of_a_sent_evening_is_not_sent(self):
        self.tick(self.episodes[0])

        set_watched(self.user, self.episodes[0], rating=4.0, fill_only=True, sent=False)

        watch = TvWatch.objects.get(user=self.user, episode=self.episodes[0])
        self.assertTrue(watch.activity.backfilled)

    def test_a_grade_in_an_old_evening_is_a_slip_of_its_own_hour(self):
        self.tick(self.episodes[0])
        watch = TvWatch.objects.get(user=self.user, episode=self.episodes[0])
        aged(self.evening(), watch)
        self.correct(watch, rating=4.0)
        evening = self.evening()

        with self.captureOnCommitCallbacks(execute=True):
            remove_viewing(TvWatch.objects.get(pk=watch.pk))

        self.assertFalse(TvWatch.all_viewings.filter(pk=watch.pk).exists())
        evening.activity.refresh_from_db()
        self.assertEqual(evening.activity.type, "Create")

    def test_an_evening_emptied_after_the_hour_keeps_the_row_its_post_hangs_on(self):
        self.tick(self.episodes[0])
        aged(self.evening(), TvWatch.objects.get(user=self.user, episode=self.episodes[0]))

        with self.captureOnCommitCallbacks(execute=True):
            remove_viewing(TvWatch.objects.get(user=self.user, episode=self.episodes[0]))

        evening = self.evening()
        self.assertEqual(evening.activity.type, "Create")
        self.assertIsNotNone(evening.closed_at)

    def test_episodes_swept_away_together_date_their_evening_by_the_latest(self):
        self.tick(self.episodes[0])
        aged(self.evening(), TvWatch.objects.get(user=self.user, episode=self.episodes[0]))
        self.tick(self.episodes[1])
        published = self.evening().activity

        with self.captureOnCommitCallbacks(execute=True):
            untick_episodes(self.user, self.episodes[:2])

        published.refresh_from_db()
        self.assertEqual(published.type, "Delete")

    def test_a_season_finished_as_a_record_leaves_a_public_watching_standing(self):
        set_standing(self.user, self.season, TvProgress.WATCHING)
        watching = self.standing().activity

        catch_up(
            self.user, self.episodes, watched_date=timezone.now() - datetime.timedelta(days=40)
        )

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Create")

    def test_the_only_episode_of_an_evening_moved_to_another_day_moves_its_evening(self):
        self.tick(self.episodes[0])
        watch = TvWatch.objects.get(user=self.user, episode=self.episodes[0])
        moved_to = timezone.now() - datetime.timedelta(days=5)

        self.correct(watch, watched_date=moved_to)

        watch.refresh_from_db()
        self.assertIsNone(watch.activity_id)
        self.assertEqual(FediActivity.objects.filter(type__in=("Create", "Update")).count(), 1)
        said = self.evening().activity.payload["object"]
        self.assertTrue(
            said["startTime"].startswith(timezone.localdate(moved_to).isoformat()), said
        )

    def test_the_only_episode_of_an_evening_given_no_date_leaves_it(self):
        self.tick(self.episodes[0])
        watch = TvWatch.objects.get(user=self.user, episode=self.episodes[0])

        self.correct(watch, watched_date=None, watched_precision=Precision.UNKNOWN)

        watch.refresh_from_db()
        self.assertIsNone(watch.session_id)

    def test_the_only_episode_of_an_evening_dated_to_a_month_leaves_it(self):
        self.tick(self.episodes[0])
        watch = TvWatch.objects.get(user=self.user, episode=self.episodes[0])

        self.correct(
            watch,
            watched_date=datetime.datetime(2024, 3, 1, tzinfo=datetime.UTC),
            watched_precision=Precision.MONTH,
        )

        watch.refresh_from_db()
        self.assertIsNone(watch.session_id)
        self.assertIsNotNone(watch.activity_id)

    def test_an_old_play_keeps_out_of_tonight_s_evening(self):
        moment = timezone.now()
        with transaction.atomic():
            play = tick_in_a_run(self.user, self.episodes[0], moment, sent=False)
            settle_watch_session(play.session, moment, sent=False)

        self.tick(self.episodes[1])

        tonight = TvWatch.objects.get(user=self.user, episode=self.episodes[1]).session
        self.assertEqual(tonight.ticks.count(), 1)
        self.assertFalse(tonight.activity.backfilled)

    def test_a_kept_evening_is_not_taken_down_by_a_later_slip(self):
        self.tick(self.episodes[0])
        evening = self.evening()
        aged(evening, TvWatch.objects.get(user=self.user, episode=self.episodes[0]))
        with self.captureOnCommitCallbacks(execute=True):
            untick_episodes(self.user, [self.episodes[0]])
        again = log_viewing(
            self.user,
            TvWatch(
                user=self.user,
                episode=self.episodes[0],
                watched_date=timezone.now(),
                visibility="public",
            ),
            was=None,
        )

        with self.captureOnCommitCallbacks(execute=True):
            remove_viewing(TvWatch.objects.get(pk=again.pk))

        evening.activity.refresh_from_db()
        self.assertEqual(evening.activity.type, "Create")

    def test_a_dropped_standing_cleared_by_an_episode_keeps_its_row(self):
        set_standing(self.user, self.season, TvProgress.DROPPED)
        dropped = self.standing()
        TvProgress.objects.filter(pk=dropped.pk).update(
            updated_at=timezone.now() - datetime.timedelta(days=1)
        )

        self.tick(self.episodes[0])

        kept = TvProgress.objects.get(pk=dropped.pk)
        self.assertIsNotNone(kept.removed_at)
        self.assertEqual(kept.activity_id, dropped.activity_id)

    def test_changing_who_sees_a_season_from_its_picker_warns_too(self):
        self.marked_by_hand()
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.id]),
            {
                "watched_date": (timezone.localdate() - datetime.timedelta(days=2)).isoformat(),
                "date_order": "ymd",
                "visibility": "followers",
                "episode": [episode.id for episode in self.episodes],
            },
            follow=True,
        )

        self.assertContains(response, "replies and reactions to the old post are gone")

    def picked_again(self, **changes):
        held = TvWatch.objects.get(user=self.user, season=self.season)
        self.client.force_login(self.user)
        return self.client.post(
            reverse("tv_mark_watched", args=["season", self.season.id]),
            {
                "watched_date": timezone.localdate(held.watched_date).isoformat(),
                "date_order": "ymd",
                "visibility": held.visibility,
                "episode": [episode.id for episode in self.episodes],
                **changes,
            },
            follow=True,
        )

    def test_a_picker_saved_as_it_stood_says_nothing_changed(self):
        self.marked_by_hand()
        notes = FediActivity.objects.count()

        response = self.picked_again()

        self.assertContains(response, "Nothing changed.")
        self.assertEqual(FediActivity.objects.count(), notes)

    def test_a_picker_that_clears_an_episode_is_saved(self):
        self.marked_by_hand()

        response = self.picked_again(episode=[self.episodes[0].id])

        self.assertNotContains(response, "Nothing changed.")
        self.assertFalse(TvWatch.objects.filter(episode=self.episodes[2]).exists())

    def test_an_edit_saved_as_it_stood_says_nothing_changed(self):
        self.marked_by_hand()
        held = TvWatch.objects.get(user=self.user, season=self.season)
        notes = FediActivity.objects.count()
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("tv_edit_watch", args=[held.id]),
            {
                "watched_date": timezone.localdate(held.watched_date).isoformat(),
                "date_order": "ymd",
                "visibility": held.visibility,
                "rating": "",
                "review": "",
            },
            follow=True,
        )

        self.assertContains(response, "Nothing changed.")
        self.assertEqual(FediActivity.objects.count(), notes)

    # --- Rewatching --------------------------------------------------------------

    def test_a_season_watched_again_today_is_a_rewatch_and_ticks_nothing(self):
        self.marked_by_hand()
        ticks = TvWatch.objects.filter(user=self.user, episode__isnull=False).count()
        self.client.force_login(self.user)

        self.client.post(reverse("tv_quick_watch", args=["season", self.season.id]))

        again = TvWatch.objects.filter(user=self.user, season=self.season).order_by("-pk").first()
        self.assertEqual(TvWatch.objects.filter(user=self.user, season=self.season).count(), 2)
        self.assertTrue(again.activity.payload["object"]["content"].startswith("<p>Rewatched "))
        self.assertFalse(again.activity.backfilled)
        self.assertEqual(
            TvWatch.objects.filter(user=self.user, episode__isnull=False).count(), ticks
        )

    def test_an_episode_watched_again_twice_today_is_logged_once(self):
        set_watched(
            self.user,
            self.episodes[0],
            watched_date=timezone.now() - datetime.timedelta(days=3),
        )
        self.client.force_login(self.user)
        url = reverse("tv_quick_watch", args=["episode", self.episodes[0].id])

        self.client.post(url)
        response = self.client.post(url, follow=True)

        self.assertEqual(
            TvWatch.objects.filter(user=self.user, episode=self.episodes[0]).count(), 2
        )
        self.assertContains(response, "Nothing changed.")

    def test_an_episode_rewatch_before_its_first_viewing_is_refused(self):
        set_watched(
            self.user,
            self.episodes[0],
            watched_date=timezone.now() - datetime.timedelta(days=3),
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("tv_watch_again", args=["episode", self.episodes[0].id]),
            {
                "watched_date": (timezone.localdate() - datetime.timedelta(days=9)).isoformat(),
                "date_order": "ymd",
                "visibility": "public",
            },
        )

        self.assertContains(response, "Your first viewing is dated")
        self.assertEqual(
            TvWatch.objects.filter(user=self.user, episode=self.episodes[0]).count(), 1
        )

    def test_a_rewatch_after_an_undated_viewing_keeps_both(self):
        episode = self.episodes[0]
        two_days_ago = (timezone.localdate() - datetime.timedelta(days=2)).isoformat()
        self.client.force_login(self.user)
        for url, data in (
            (reverse("tv_quick_watch", args=["episode", episode.id]), {}),
            (
                reverse("tv_watch_again", args=["episode", episode.id]),
                {"watched_date": two_days_ago, "date_order": "ymd", "visibility": "public"},
            ),
        ):
            with self.subTest(url=url):
                TvWatch.objects.filter(user=self.user).delete()
                undated = TvWatch.objects.create(
                    user=self.user, episode=episode, watched_precision=Precision.UNKNOWN, rating=4.0
                )

                self.client.post(url, data)

                rewatch = TvWatch.objects.filter(user=self.user, episode=episode).latest("pk")
                self.assertNotEqual(rewatch.pk, undated.pk)
                self.assertIsNone(rewatch.rating)
                content = rewatch.activity.payload["object"]["content"]
                self.assertTrue(content.startswith("<p>Rewatched "), content)
                undated.refresh_from_db()
                self.assertEqual((undated.watched_date, undated.rating), (None, 4.0))

    def test_the_season_menu_offers_to_watch_it_again(self):
        self.marked_by_hand()
        self.client.force_login(self.user)

        response = self.client.get(self.season.get_absolute_url())

        self.assertContains(response, "Watched again today")
        self.assertContains(response, reverse("tv_watch_again", args=["season", self.season.id]))

    def test_a_season_watched_again_says_it_was_rewatched(self):
        self.marked_by_hand()
        again = TvWatch(
            user=self.user,
            season=self.season,
            watched_date=timezone.now(),
            watched_precision=Precision.DAY,
            visibility="public",
        )

        log_viewing(self.user, again, was=None)

        again.refresh_from_db()
        content = again.activity.payload["object"]["content"]
        self.assertTrue(content.startswith("<p>Rewatched "), content)
