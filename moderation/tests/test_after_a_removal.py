"""After a moderator took a member's post down, the member's next gesture posts as any would."""

from datetime import timedelta

from django.utils import timezone

from fedi.audience import Visibility
from fedi.models import FediActivity
from moderation.services.local_accounts import entry_remove
from moviebuff.shelf_rows import asks_before_retracting
from moviebuff.viewing_dates import Precision
from movies.entries import log_viewing
from movies.models import Movie
from movies.tests.factories import logged
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatchSession
from tv.services.progress import set_progress
from tv.services.removals import untick_episodes
from tv.services.viewings import quick_watch
from tv.tests.factories import logged_watch

from .test_accounts_local import LocalAccountsTestCase


class AfterARemovalTests(LocalAccountsTestCase):
    def setUp(self):
        super().setUp()
        self.film = Movie.objects.create(tmdb_id=438631, title="Dune", overview="")
        show = TvShow.objects.create(tmdb_id=10, title="Severance")
        self.season = TvSeason.objects.create(show=show, season_number=1, episode_count=3)
        self.episodes = [
            TvEpisode.objects.create(season=self.season, episode_number=n) for n in (1, 2, 3)
        ]
        self.show = show

    def removed(self, kind, entry):
        with self.captureOnCommitCallbacks(execute=True):
            entry_remove(by=self.mod, user=self.alice, kind=kind, entry=entry)
        entry.refresh_from_db()
        return entry

    def test_a_review_written_again_is_a_new_post(self):
        entry = logged(
            user=self.alice, movie=self.film, watched_date=timezone.now(), review="Rude words"
        )
        old_note = entry.ap_object_id
        entry = self.removed("film", entry)

        log_viewing(
            self.alice,
            entry,
            watched_date=entry.watched_date,
            watched_precision=entry.watched_precision or Precision.DAY,
            rating=entry.rating,
            review="Kinder words.",
            spoiler=False,
            visibility=Visibility.PUBLIC,
        )

        entry.refresh_from_db()
        self.assertTrue(entry.ap_object_id)
        self.assertNotEqual(entry.ap_object_id, old_note)
        self.assertEqual(FediActivity.objects.get(pk=entry.activity_id).type, "Create")

    def test_an_episode_taken_out_of_a_removed_evening_posts_nothing(self):
        quick_watch(self.alice, self.episodes[0])
        quick_watch(self.alice, self.episodes[1])
        self.removed("show_run", TvWatchSession.objects.get())
        notes = FediActivity.objects.count()

        with self.captureOnCommitCallbacks(execute=True):
            untick_episodes(self.alice, [self.episodes[1]], forget=True)

        self.assertEqual(FediActivity.objects.count(), notes)

    def test_finishing_a_season_whose_post_was_removed_posts_nothing(self):
        quick_watch(self.alice, self.episodes[0])
        quick_watch(self.alice, self.episodes[1])
        viewing = logged_watch(
            user=self.alice,
            season=self.season,
            watched_date=timezone.now() - timedelta(days=3),
            rating=4.0,
            review="Rude words",
        )
        viewing = self.removed("show_viewing", viewing)

        with self.captureOnCommitCallbacks(execute=True):
            quick_watch(self.alice, self.episodes[2])

        viewing.refresh_from_db()
        self.assertEqual((viewing.ap_object_id, viewing.activity_id), ("", None))

    def test_a_standing_moved_since_is_a_new_post(self):
        entry = self.removed("show_standing", set_progress(self.alice, self.show, "watching"))

        with self.captureOnCommitCallbacks(execute=True):
            moved = set_progress(self.alice, self.show, TvProgress.DROPPED)

        moved.refresh_from_db()
        self.assertEqual(moved.pk, entry.pk)
        self.assertTrue(moved.ap_object_id)

    def test_the_member_takes_it_back_in_one_press(self):
        entry = logged(user=self.alice, movie=self.film, watched_date=timezone.now())
        FediActivity.objects.filter(pk=entry.activity_id).update(
            created_at=timezone.now() - timedelta(days=2)
        )
        entry.refresh_from_db()
        self.assertTrue(asks_before_retracting(entry))

        self.assertFalse(asks_before_retracting(self.removed("film", entry)))
