"""An evening of episodes is one post, not one post per episode.

Ticking episodes one at a time used to raise a note each, so a season binged in a
sitting arrived at everybody else's server as ten posts where a film watched the
same evening arrived as one. A run — :class:`tv.models.TvWatchSession` — is what
the note hangs on instead: the first tick raises it, every later tick inside the
window rewrites that same note, and the window closing is what makes the next tick
a new post.

The post goes out at once rather than being held back. A journal that arrives
three hours late is worse than a journal that grows, and rewriting is what
ActivityPub's Update is for.
"""

import threading
from datetime import timedelta
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity
from tv import services
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch, TvWatchSession
from tv.services import BINGE_WINDOW, leave_watch_session, quick_watch, set_watched


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class WatchSessionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.show = TvShow.objects.create(tmdb_id=1, title="The Leftovers")
        self.s1, self.e1 = self._season(1, 3)
        self.s2, self.e2 = self._season(2, 2)

    def _season(self, number, held):
        season = TvSeason.objects.create(show=self.show, season_number=number, episode_count=held)
        return season, [
            TvEpisode.objects.create(season=season, episode_number=n) for n in range(1, held + 1)
        ]

    def notes(self):
        return FediActivity.objects.filter(payload__object__watchState__isnull=False)

    def note(self):
        return self.notes().get().payload["object"]

    def session(self):
        return TvWatchSession.objects.get(user=self.user)

    def close_the_window(self):
        """Push the run's last tick far enough back that the window has shut."""
        TvWatchSession.objects.filter(user=self.user).update(
            last_tick_at=timezone.now() - BINGE_WINDOW - timedelta(minutes=1)
        )

    # --- One evening, one post ---------------------------------------------

    def test_a_whole_season_ticked_one_at_a_time_is_one_post(self):
        for episode in self.e1:
            quick_watch(self.user, episode)
        self.assertEqual(self.notes().count(), 1)

    def test_the_post_is_rewritten_in_place_rather_than_replaced(self):
        quick_watch(self.user, self.e1[0])
        first = self.note()["id"]
        activity = self.notes().get()

        quick_watch(self.user, self.e1[1])

        activity.refresh_from_db()
        self.assertEqual(self.note()["id"], first)
        self.assertEqual(activity.type, "Update")
        self.assertIn("updated", self.note())

    def test_no_episode_raises_a_note_of_its_own_inside_a_run(self):
        for episode in self.e1:
            quick_watch(self.user, episode)
        carried = TvWatch.objects.filter(user=self.user, episode__isnull=False)
        self.assertEqual(carried.count(), 3)
        self.assertFalse(carried.exclude(activity__isnull=True).exists())

    # --- What the post is about, as the run grows --------------------------

    def test_a_run_of_one_is_about_that_episode(self):
        quick_watch(self.user, self.e1[0])
        self.assertEqual(self.session().level, "episode")
        self.assertEqual(self.note()["tv"]["type"], "episode")

    def test_a_run_within_one_season_is_about_the_season(self):
        quick_watch(self.user, self.e1[0])
        quick_watch(self.user, self.e1[1])
        self.assertEqual(self.session().level, "season")
        self.assertEqual(self.note()["tv"]["type"], "season")
        self.assertIn("Watched 2 episodes of", self.note()["content"])

    def test_a_run_across_two_seasons_is_about_the_series(self):
        quick_watch(self.user, self.e1[0])
        quick_watch(self.user, self.e2[0])
        self.assertEqual(self.session().level, "show")
        self.assertEqual(self.note()["tv"]["type"], "show")

    def test_finishing_a_season_inside_the_run_says_so(self):
        for episode in self.e1:
            quick_watch(self.user, episode)
        note = self.note()
        self.assertEqual(note["watchState"], "complete")
        self.assertIn("Finished", note["content"])

    def test_stopping_part_way_says_how_far(self):
        quick_watch(self.user, self.e1[0])
        quick_watch(self.user, self.e1[1])
        note = self.note()
        self.assertEqual(note["watchState"], "progress")
        self.assertIn("Watched 2 episodes of", note["content"])

    # --- Where one run ends and the next begins ----------------------------

    def test_a_tick_after_the_window_has_shut_opens_a_new_post(self):
        quick_watch(self.user, self.e1[0])
        self.close_the_window()

        quick_watch(self.user, self.e1[1])

        self.assertEqual(TvWatchSession.objects.filter(user=self.user).count(), 2)
        self.assertEqual(self.notes().count(), 2)

    def test_the_window_slides_so_a_long_evening_is_never_cut_in_two(self):
        # Measured from the last tick, not the first: three episodes an hour
        # apart are one run however long the run goes on.
        quick_watch(self.user, self.e1[0])
        for episode in self.e1[1:]:
            TvWatchSession.objects.filter(user=self.user).update(
                last_tick_at=timezone.now() - BINGE_WINDOW + timedelta(minutes=1)
            )
            quick_watch(self.user, episode)
        self.assertEqual(TvWatchSession.objects.filter(user=self.user).count(), 1)

    def test_two_series_the_same_evening_are_two_runs(self):
        other = TvShow.objects.create(tmdb_id=2, title="Twin Peaks")
        season = TvSeason.objects.create(show=other, season_number=1, episode_count=1)
        elsewhere = TvEpisode.objects.create(season=season, episode_number=1)

        quick_watch(self.user, self.e1[0])
        quick_watch(self.user, elsewhere)

        self.assertEqual(TvWatchSession.objects.filter(user=self.user).count(), 2)
        self.assertEqual(self.notes().count(), 2)

    # --- Two ticks landing at the same instant ------------------------------

    def test_the_database_refuses_a_second_open_run_on_one_series(self):
        quick_watch(self.user, self.e1[0])

        with self.assertRaises(IntegrityError), transaction.atomic():
            TvWatchSession.objects.create(
                user=self.user,
                series=self.show,
                episode=self.e1[1],
                last_tick_at=timezone.now(),
            )

    def test_a_writer_that_saw_no_run_joins_the_one_that_won(self):
        """The race itself: a tick reads "nothing open" after another has opened it.

        Two events for the same series arrive in the same second and two workers
        read the runs table before either has written to it. The second writer's
        read is blind here, which is exactly what its transaction would see, and
        what it must not do is publish a second post about the same evening.
        """
        quick_watch(self.user, self.e1[0])
        reads = []
        honest = services._open_run

        def blind_the_first_read(user, series):
            reads.append(None)
            return None if len(reads) == 1 else honest(user, series)

        with mock.patch.object(services, "_open_run", blind_the_first_read):
            quick_watch(self.user, self.e1[1])

        run = self.session()
        self.assertEqual(TvWatchSession.objects.filter(user=self.user).count(), 1)
        self.assertEqual(self.notes().count(), 1)
        self.assertEqual(run.ticks.count(), 2)
        self.assertEqual(run.season_id, self.s1.pk)
        self.assertIn("Watched 2 episodes of", self.note()["content"])

    def test_a_run_the_window_has_left_behind_says_it_is_closed(self):
        quick_watch(self.user, self.e1[0])
        first = self.session()
        self.close_the_window()

        quick_watch(self.user, self.e1[1])

        first.refresh_from_db()
        self.assertIsNotNone(first.closed_at)
        self.assertEqual(
            TvWatchSession.objects.filter(user=self.user, closed_at__isnull=True).count(), 1
        )

    def test_an_emptied_run_leaves_the_place_open_again(self):
        quick_watch(self.user, self.e1[0])
        TvWatch.objects.get(user=self.user, episode=self.e1[0]).delete()

        quick_watch(self.user, self.e1[1])

        self.assertEqual(
            TvWatchSession.objects.filter(user=self.user, closed_at__isnull=True).count(), 1
        )

    # --- Saying something about one episode --------------------------------

    def test_a_graded_episode_leaves_the_run_and_speaks_for_itself(self):
        for episode in self.e1[:2]:
            quick_watch(self.user, episode)
        watch = TvWatch.objects.get(user=self.user, episode=self.e1[1])
        watch.rating = 5.0
        watch.review = "the finest hour of television ever made"
        watch.save()

        leave_watch_session(watch)

        watch.refresh_from_db()
        self.assertIsNone(watch.session_id)
        self.assertIsNotNone(watch.activity_id)
        # Two posts now: the run, one episode lighter, and the episode's own.
        self.assertEqual(self.notes().count(), 2)
        self.assertEqual(self.session().level, "episode")

    def test_a_run_emptied_of_its_last_tick_leaves_its_post_where_it_was(self):
        quick_watch(self.user, self.e1[0])
        watch = TvWatch.objects.get(user=self.user, episode=self.e1[0])
        watch.rating = 4.0
        watch.save()

        leave_watch_session(watch)

        self.assertFalse(TvWatchSession.objects.filter(user=self.user).exists())
        # The run's note was published; nobody unsays a published sentence.
        self.assertFalse(FediActivity.objects.filter(type="Delete").exists())

    # --- The picker is a different gesture ---------------------------------

    def test_the_picker_opens_no_run_and_speaks_at_its_own_level(self):
        # Marking a season is one deliberate statement about the season, not a
        # run of episodes discovered one at a time.
        set_watched(self.user, self.s1, episodes_watched=self.e1)
        self.assertFalse(TvWatchSession.objects.filter(user=self.user).exists())
        self.assertEqual(self.notes().count(), 1)
        self.assertEqual(self.note()["tv"]["type"], "season")


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class TakingAnEpisodeBackReachesThePostTests(TestCase):
    """A run that said "Finished" has to be able to stop saying it.

    The shelf drops back the moment an episode is taken back, but the note is on
    everybody else's server and only an Update reaches it. Left alone, the two
    disagreed for good — the page said a season was under way while every peer
    holding the post read that it was over.
    """

    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.show = TvShow.objects.create(tmdb_id=1, title="Show")
        self.season = TvSeason.objects.create(show=self.show, season_number=1, episode_count=3)
        self.episodes = [
            TvEpisode.objects.create(
                season=self.season,
                episode_number=n,
                air_date=timezone.localdate() - timedelta(days=30),
            )
            for n in (1, 2, 3)
        ]

    def note(self, run):
        run.refresh_from_db()
        return run.activity.payload["object"]

    def test_the_note_stops_saying_finished(self):
        for episode in self.episodes:
            quick_watch(self.user, episode)
        run = TvWatchSession.objects.get(user=self.user)
        self.assertEqual(self.note(run)["watchState"], "complete")

        with self.captureOnCommitCallbacks(execute=True):
            TvWatch.objects.filter(user=self.user, episode=self.episodes[2]).delete()

        said = self.note(run)
        self.assertEqual(said["watchState"], "progress")
        self.assertIn("Watched 2 episodes of", said["content"])

    def test_a_run_emptied_by_deletion_goes_without_unsaying_itself(self):
        quick_watch(self.user, self.episodes[0])
        published = FediActivity.objects.filter(payload__object__watchState__isnull=False).count()

        with self.captureOnCommitCallbacks(execute=True):
            TvWatch.objects.filter(user=self.user, episode=self.episodes[0]).delete()

        self.assertFalse(TvWatchSession.objects.filter(user=self.user).exists())
        self.assertEqual(
            FediActivity.objects.filter(payload__object__watchState__isnull=False).count(),
            published,
        )


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class GradingAnEpisodeTakesItOutOfTheRunTests(TestCase):
    """Every path that grades an episode, not only the one nothing links to.

    `leave_watch_session` was called from the log form alone, and no control in
    the interface leads there: the pencil on an episode row goes through
    `set_watched`. So a graded episode stayed in the run, the run went on counting
    it, and the same episode was announced twice — once by the run and once on its
    own.
    """

    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.client.force_login(self.user)
        self.show = TvShow.objects.create(tmdb_id=2, title="Show")
        self.season = TvSeason.objects.create(show=self.show, season_number=1, episode_count=4)
        self.episodes = [
            TvEpisode.objects.create(
                season=self.season,
                episode_number=n,
                air_date=timezone.localdate() - timedelta(days=30),
            )
            for n in (1, 2, 3, 4)
        ]

    def test_the_pencil_on_an_episode_row_takes_it_out_of_the_run(self):
        for episode in self.episodes[:3]:
            quick_watch(self.user, episode)
        run = TvWatchSession.objects.get(user=self.user)

        set_watched(self.user, self.episodes[1], rating=5.0, review="the finest hour")

        watch = TvWatch.objects.get(user=self.user, episode=self.episodes[1])
        self.assertIsNone(watch.session_id)
        self.assertIsNotNone(watch.activity_id)
        run.refresh_from_db()
        self.assertEqual(run.ticks.count(), 2)
        self.assertIn("Watched 2 episodes of", run.activity.payload["object"]["content"])

    def test_the_same_episode_is_never_announced_twice(self):
        for episode in self.episodes[:3]:
            quick_watch(self.user, episode)

        set_watched(self.user, self.episodes[1], rating=5.0)

        run = TvWatchSession.objects.get(user=self.user)
        counted = run.ticks.values_list("episode_id", flat=True)
        self.assertNotIn(self.episodes[1].pk, counted)


@skipUnless(
    connection.features.has_select_for_update,
    "the hold this proves is a row lock, and SQLite has none",
)
class TicksLandingTogetherTests(TransactionTestCase):
    """Two workers, one series, the same instant — the case one connection cannot stage.

    A media server marking a season played posts an event per episode in the same
    second, and the workers that read them run side by side. Every other test here
    runs on a single connection, where finding the run and holding it look alike;
    this one opens two and lets them race.
    """

    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.show = TvShow.objects.create(tmdb_id=1, title="The Leftovers")
        self.season = TvSeason.objects.create(show=self.show, season_number=1, episode_count=2)
        self.episodes = [
            TvEpisode.objects.create(season=self.season, episode_number=number) for number in (1, 2)
        ]

    def test_two_ticks_at_the_same_instant_make_one_run(self):
        together = threading.Barrier(len(self.episodes))
        raised = []

        def tick(episode):
            try:
                together.wait(timeout=5)
                quick_watch(self.user, episode)
            except Exception as error:  # noqa: BLE001 — reported, not swallowed
                raised.append(error)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=tick, args=(episode,)) for episode in self.episodes]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual([str(error) for error in raised], [])
        run = TvWatchSession.objects.get(user=self.user)
        self.assertEqual(run.ticks.count(), 2)
        self.assertEqual(run.season_id, self.season.pk)
        self.assertIsNone(run.closed_at)
