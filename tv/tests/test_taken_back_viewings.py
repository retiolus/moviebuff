"""A viewing the member took back counts nowhere, and is remembered anyway.

This is the half of the shelf rule with teeth. A viewing feeds the progress bar,
the roll-up from episode to season to series, the rating averages and the diary,
so a reader that went on counting one taken back would be wrong in silence. The
default manager forgets it — see :mod:`moviebuff.shelf_rows` — and these hold that
every count agrees, while the history alone still shows the gesture.
"""

from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity
from moviebuff.shelf_rows import CORRECTION_WINDOW
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.selectors import member_rating, own_rating, show_progress, subject_history
from tv.services.removals import remove_viewing
from tv.services.viewings import quick_watch, set_watched


class TakenBackViewingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2, 3)
        ]

    def age_out(self, row):
        long_ago = timezone.now() - CORRECTION_WINDOW - timedelta(days=30)
        TvWatch.all_viewings.filter(pk=row.pk).update(created_at=long_ago)
        FediActivity.objects.filter(pk=row.activity_id).update(created_at=long_ago)
        row.refresh_from_db()
        return row

    def test_a_taken_back_tick_stops_counting_towards_progress(self):
        for episode in self.episodes[:2]:
            quick_watch(self.user, episode)
        self.assertEqual(show_progress(self.user, self.show), (2, 3))

        watch = self.age_out(TvWatch.objects.get(user=self.user, episode=self.episodes[1]))
        remove_viewing(watch)

        self.assertEqual(show_progress(self.user, self.show), (1, 3))

    def test_a_taken_back_grade_stops_counting_towards_the_average(self):
        # The failure nobody would ever notice: a grade the member retracted going
        # on pulling their own average, and the show's, for ever.
        other = User.objects.create_user("other", password="pass-for-tests")
        set_watched(self.user, self.show, rating=1.0)
        set_watched(other, self.show, rating=5.0)
        self.assertEqual(member_rating(self.show)[1], 2)

        remove_viewing(self.age_out(TvWatch.objects.get(user=self.user, show=self.show)))

        average, graders = member_rating(self.show)
        self.assertEqual(graders, 1)
        self.assertEqual(average, 5.0)
        self.assertIsNone(own_rating(self.user, self.show))

    def test_the_history_is_the_one_place_that_still_shows_it(self):
        quick_watch(self.user, self.episodes[0])
        watch = self.age_out(TvWatch.objects.get(user=self.user, episode=self.episodes[0]))
        remove_viewing(watch)

        rows = subject_history(self.show, self.user)
        taken_back = [row for row in rows if row["kind"] == "watch"]
        self.assertEqual(len(taken_back), 1)
        self.assertIsNotNone(taken_back[0]["removed"])

    def test_a_viewing_taken_back_within_the_hour_leaves_no_trace_at_all(self):
        quick_watch(self.user, self.episodes[0])
        watch = TvWatch.objects.get(user=self.user, episode=self.episodes[0])

        remove_viewing(watch)

        self.assertFalse(TvWatch.all_viewings.filter(pk=watch.pk).exists())
        # Not one line about it anywhere, unlike the taken-back viewing above.
        # (The standing counted from it is the caller's to recompute — see
        # :func:`tv.services.viewings.unmark_watched`, which does.)
        self.assertEqual(
            [row for row in subject_history(self.show, self.user) if row["kind"] == "watch"], []
        )


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class TakenBackViewingFederationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        TvSeason.objects.create(show=cls.show, season_number=1, episode_count=1)

    def activities(self):
        return FediActivity.objects.filter(actor=self.user.fediactor)

    def test_an_old_viewing_keeps_its_note_and_leaves_the_watched_shelf(self):
        set_watched(self.user, self.show, rating=4.0)
        watch = TvWatch.objects.get(user=self.user, show=self.show)
        long_ago = timezone.now() - CORRECTION_WINDOW - timedelta(days=30)
        TvWatch.all_viewings.filter(pk=watch.pk).update(created_at=long_ago)
        FediActivity.objects.filter(pk=watch.activity_id).update(created_at=long_ago)
        watch.refresh_from_db()

        remove_viewing(watch)

        self.assertEqual(self.activities().filter(type="Create").count(), 1)
        removal = self.activities().get(type="Remove")
        self.assertTrue(removal.payload["target"].endswith("/shelf/complete"))

    def test_a_viewing_taken_back_at_once_takes_its_note_with_it(self):
        set_watched(self.user, self.show, rating=4.0)
        remove_viewing(TvWatch.objects.get(user=self.user, show=self.show))

        self.assertEqual(self.activities().get().type, "Delete")
        self.assertFalse(self.activities().filter(type="Remove").exists())
