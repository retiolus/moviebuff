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
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity
from fedi.services.notes import withdraw_note
from moviebuff.shelf_rows import CORRECTION_WINDOW
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch, TvWatchSession
from tv.services import runs
from tv.services.removals import remove_viewing
from tv.services.runs import BINGE_WINDOW, leave_watch_session
from tv.services.viewings import quick_watch, set_watched
from tv.signals import restate_watch_session
from tv.tests.factories import destroyed, rewritten


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class WatchSessionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="The Leftovers")

    def setUp(self):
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
        self.assertIn("Watched S01E01–E02 of", self.note()["content"])

    def test_a_run_never_climbs_past_the_season_it_is_on(self):
        quick_watch(self.user, self.e1[0])
        quick_watch(self.user, self.e2[0])
        self.assertFalse(TvWatchSession.objects.filter(user=self.user, show__isnull=False).exists())
        said = {note.payload["object"]["tv"]["type"] for note in self.notes()}
        self.assertEqual(said, {"episode"})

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
        self.assertIn("Watched S01E01–E02 of", note["content"])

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
        honest = runs._open_run

        def blind_the_first_read(user, series):
            reads.append(None)
            return None if len(reads) == 1 else honest(user, series)

        with mock.patch.object(runs, "_open_run", blind_the_first_read):
            quick_watch(self.user, self.e1[1])

        run = self.session()
        self.assertEqual(TvWatchSession.objects.filter(user=self.user).count(), 1)
        self.assertEqual(self.notes().count(), 1)
        self.assertEqual(run.ticks.count(), 2)
        self.assertEqual(run.season_id, self.s1.pk)
        self.assertIn("Watched S01E01–E02 of", self.note()["content"])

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
        with self.captureOnCommitCallbacks(execute=True):
            destroyed(TvWatch.objects.get(user=self.user, episode=self.e1[0]))
        self.assertFalse(TvWatchSession.objects.filter(user=self.user).exists())

        quick_watch(self.user, self.e1[1])

        self.assertEqual(
            TvWatchSession.objects.filter(user=self.user, closed_at__isnull=True).count(), 1
        )

    # --- The season boundary ends a run -------------------------------------

    def open_run(self):
        return TvWatchSession.objects.get(user=self.user, closed_at__isnull=True)

    def test_crossing_into_another_season_ends_the_run_there(self):
        for episode in self.e1:
            quick_watch(self.user, episode)

        quick_watch(self.user, self.e2[0])

        self.assertEqual(TvWatchSession.objects.filter(user=self.user).count(), 2)
        self.assertEqual(self.notes().count(), 2)

    def test_a_season_left_part_way_ends_its_run_just_the_same(self):
        # The season behind was not finished and is not required to be: what was
        # said about it was "as far as I got", and that is still a sentence the
        # next season must not rewrite.
        quick_watch(self.user, self.e1[0])

        quick_watch(self.user, self.e2[0])

        self.assertEqual(TvWatchSession.objects.filter(user=self.user).count(), 2)
        self.assertEqual(self.notes().count(), 2)

    def test_the_season_behind_keeps_the_post_that_said_so(self):
        for episode in self.e1:
            quick_watch(self.user, episode)
        activity = self.notes().get()
        said_then = activity.payload["object"]["id"]

        quick_watch(self.user, self.e2[0])

        activity.refresh_from_db()
        said = activity.payload["object"]
        self.assertEqual(said["id"], said_then)
        self.assertEqual(said["watchState"], "complete")
        self.assertIn("Finished", said["content"])
        self.assertEqual(said["tv"]["type"], "season")
        self.assertEqual(said["tv"]["season_number"], 1)

    def test_the_next_season_starts_a_run_of_its_own(self):
        for episode in self.e1:
            quick_watch(self.user, episode)

        quick_watch(self.user, self.e2[0])

        run = self.open_run()
        self.assertEqual(run.episode_id, self.e2[0].pk)
        self.assertEqual(run.ticks.count(), 1)
        closed = TvWatchSession.objects.get(user=self.user, closed_at__isnull=False)
        self.assertEqual(closed.season_id, self.s1.pk)

    def test_the_new_run_gathers_the_rest_of_the_evening(self):
        for episode in self.e1 + self.e2:
            quick_watch(self.user, episode)

        self.assertEqual(self.notes().count(), 2)
        run = self.open_run()
        self.assertEqual(run.season_id, self.s2.pk)
        said = run.activity.payload["object"]
        self.assertEqual(said["watchState"], "complete")
        self.assertIn("Finished", said["content"])

    def test_going_back_to_the_season_behind_is_a_run_of_its_own_again(self):
        # Bouncing between seasons is not one evening either. Each crossing ends
        # what was open, whichever direction it goes in.
        quick_watch(self.user, self.e1[0])
        quick_watch(self.user, self.e2[0])

        quick_watch(self.user, self.e1[1])

        self.assertEqual(TvWatchSession.objects.filter(user=self.user).count(), 3)
        self.assertEqual(self.notes().count(), 3)
        self.assertEqual(self.open_run().episode_id, self.e1[1].pk)

    # --- Saying something about one episode --------------------------------

    def test_a_graded_episode_leaves_the_run_and_speaks_for_itself(self):
        for episode in self.e1[:2]:
            quick_watch(self.user, episode)
        watch = TvWatch.objects.get(user=self.user, episode=self.e1[1])
        rewritten(watch, rating=5.0, review="the finest hour of television ever made")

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
        rewritten(watch, rating=4.0)

        leave_watch_session(watch)

        # Nothing held open for the next tick, and nothing ticked in it.
        run = TvWatchSession.objects.get(user=self.user)
        self.assertIsNotNone(run.closed_at)
        self.assertFalse(run.ticks.exists())
        # The episode was watched and still is, so what the run said stays true.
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
class WhichEpisodesTheEveningCoveredTests(TestCase):
    """A run says which episodes it covered, not merely how many of them.

    Three evenings on one season published three sentences nobody could tell
    apart, and drew three cards that were word for word the same: a shelf state
    was all either had to go on, and "season one is under way" is as true of the
    third evening as of the first.

    The stretches are said in the note's own sentence and carried beside it as a
    field, so that the sentence a server without MovieBuff renders and the card a
    server with it draws are the same statement.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Kaamelott")

    def setUp(self):
        self.s1, self.e1 = self._season(1, 20)
        self.s2, self.e2 = self._season(2, 4)

    def _season(self, number, held):
        season = TvSeason.objects.create(show=self.show, season_number=number, episode_count=held)
        return season, [
            TvEpisode.objects.create(season=season, episode_number=n) for n in range(1, held + 1)
        ]

    def note(self):
        return (
            FediActivity.objects.filter(payload__object__watchState__isnull=False)
            .get()
            .payload["object"]
        )

    def watch(self, episodes):
        for episode in episodes:
            quick_watch(self.user, episode)

    def test_two_in_a_row_are_one_stretch_like_any_other(self):
        self.watch(self.e1[:2])
        self.assertIn("Watched S01E01–E02 of", self.note()["content"])

    def test_a_longer_stretch_is_read_from_one_end_to_the_other(self):
        self.watch(self.e1[:5])
        self.assertIn("Watched S01E01–E05 of", self.note()["content"])

    def test_a_gap_makes_two_stretches(self):
        self.watch(self.e1[:2] + self.e1[4:9])
        self.assertIn("Watched S01E01–E02, S01E05–E09 of", self.note()["content"])

    def test_a_run_stops_at_the_season_it_is_on(self):
        # The stretches never cross a season, because a run never does: the two
        # halves of this evening are two runs, and each says its own numbers.
        self.watch(self.e1[18:] + self.e2[:2])
        said = [
            activity.payload["object"]["content"]
            for activity in FediActivity.objects.filter(
                payload__object__watchState__isnull=False
            ).order_by("pk")
        ]
        self.assertIn("Watched S01E19–E20 of", said[0])
        self.assertIn("Watched S02E01–E02 of", said[1])

    def test_an_evening_in_too_many_pieces_gives_the_count_instead(self):
        self.watch([self.e1[0], self.e1[2], self.e1[4], self.e1[6]])
        self.assertIn("Watched 4 episodes of", self.note()["content"])

    def test_the_stretches_travel_as_a_field_of_their_own(self):
        self.watch(self.e1[:2] + self.e1[4:9])
        self.assertEqual(
            self.note()["tv"]["watched"],
            [
                {"season_number": 1, "first": 1, "last": 2},
                {"season_number": 1, "first": 5, "last": 9},
            ],
        )

    def test_the_field_is_carried_even_when_the_sentence_gives_up(self):
        self.watch([self.e1[0], self.e1[2], self.e1[4], self.e1[6]])
        self.assertEqual(len(self.note()["tv"]["watched"]), 4)

    def test_the_evening_is_restated_as_it_grows(self):
        self.watch(self.e1[:2])
        self.assertEqual(
            self.note()["tv"]["watched"], [{"season_number": 1, "first": 1, "last": 2}]
        )

        self.watch(self.e1[2:3])

        self.assertEqual(
            self.note()["tv"]["watched"], [{"season_number": 1, "first": 1, "last": 3}]
        )
        self.assertIn("Watched S01E01–E03 of", self.note()["content"])

    def test_an_episodes_own_note_does_not_say_it_twice(self):
        self.watch(self.e1[:1])
        said = self.note()
        self.assertEqual(said["tv"]["type"], "episode")
        self.assertNotIn("watched", said["tv"])


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class RestatingWhatWasAlreadyPublishedTests(TestCase):
    """Evenings published before a note said which episodes they covered.

    Those posts are on other servers, where they still read as three identical
    sentences about one season. Only an ``Update`` reaches them, so the wording
    is corrected and the correction published.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="The Leftovers")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 2, 3)
        ]

    def run_of(self, episodes):
        for episode in episodes:
            quick_watch(self.user, episode)
        return TvWatchSession.objects.filter(user=self.user).order_by("pk").first()

    def published_the_old_way(self, run):
        """Put a run's note back as it read before a note carried the stretches."""
        note = run.activity.payload["object"]
        note["tv"].pop("watched", None)
        note["content"] = "Watched 2 episodes of <a href='/'>The Leftovers</a> on 2026-09-01."
        run.activity.type = "Create"
        run.activity.payload.pop("updated", None)
        note.pop("updated", None)
        run.activity.save(update_fields=["type", "payload"])
        return run.activity.ap_id, note["id"]

    def test_the_post_is_restated_where_it_stands(self):
        run = self.run_of(self.episodes[:2])
        was, note_id = self.published_the_old_way(run)

        self.assertTrue(restate_watch_session(run))

        run.refresh_from_db()
        note = run.activity.payload["object"]
        self.assertIn("Watched S01E01–E02 of", note["content"])
        self.assertEqual(note["tv"]["watched"], [{"season_number": 1, "first": 1, "last": 2}])
        # The same post, corrected — not a second one about the same evening.
        self.assertEqual(note["id"], note_id)
        self.assertEqual(run.activity.type, "Update")
        self.assertNotEqual(run.activity.ap_id, was)
        self.assertIn("updated", note)

    def test_what_the_evening_said_is_not_counted_afresh(self):
        # The season was finished later, in a sitting of its own. That must not
        # turn an evening's post into "Finished".
        run = self.run_of(self.episodes[:2])
        self.published_the_old_way(run)
        TvWatchSession.objects.filter(pk=run.pk).update(
            last_tick_at=timezone.now() - BINGE_WINDOW - timedelta(minutes=1)
        )
        quick_watch(self.user, self.episodes[2])

        restate_watch_session(run)

        run.refresh_from_db()
        note = run.activity.payload["object"]
        self.assertEqual(note["watchState"], "progress")
        self.assertIn("Watched S01E01–E02 of", note["content"])
        self.assertNotIn("Finished", note["content"])

    def test_an_evening_of_one_episode_gains_where_the_season_stands(self):
        # Its sentence does not move — the link names the episode — but the note
        # now says how the season is going, which is what a card puts its badge
        # beside.
        run = self.run_of(self.episodes[:1])

        self.assertTrue(restate_watch_session(run))

        note = FediActivity.objects.get(pk=run.activity_id).payload["object"]
        self.assertEqual(note["watchState"], "complete")
        self.assertEqual(note["tv"]["stands"], "progress")


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class TakingAnEpisodeBackReachesThePostTests(TestCase):
    """A run that said "Finished" has to be able to stop saying it.

    The shelf drops back the moment an episode is taken back, but the note is on
    everybody else's server and only an Update reaches it. Left alone, the two
    disagreed for good — the page said a season was under way while every peer
    holding the post read that it was over.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        cls.episodes = [
            TvEpisode.objects.create(
                season=cls.season,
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
            destroyed(*TvWatch.objects.filter(user=self.user, episode=self.episodes[2]))

        said = self.note(run)
        self.assertEqual(said["watchState"], "progress")
        self.assertIn("Watched S01E01–E02 of", said["content"])

    def take_back(self, episode):
        with self.captureOnCommitCallbacks(execute=True):
            remove_viewing(TvWatch.objects.get(user=self.user, episode=episode))

    def test_a_run_taken_back_at_once_takes_its_post_with_it(self):
        quick_watch(self.user, self.episodes[0])
        run = TvWatchSession.objects.get(user=self.user)
        published, note_id = run.activity, run.ap_object_id

        with mock.patch("fedi.services.notes.enqueue_fanout") as fanout:
            self.take_back(self.episodes[0])

        self.assertFalse(TvWatchSession.objects.filter(user=self.user).exists())
        published.refresh_from_db()
        self.assertEqual(published.type, "Delete")
        self.assertEqual(published.payload["object"], note_id)
        fanout.assert_called_once_with(published)

    def test_a_run_goes_with_its_last_tick_and_not_before(self):
        for episode in self.episodes[:2]:
            quick_watch(self.user, episode)
        published = TvWatchSession.objects.get(user=self.user).activity

        self.take_back(self.episodes[0])
        published.refresh_from_db()
        self.assertNotEqual(published.type, "Delete")

        self.take_back(self.episodes[1])
        published.refresh_from_db()
        self.assertEqual(published.type, "Delete")

    def test_the_same_episode_ticked_again_is_a_new_post(self):
        quick_watch(self.user, self.episodes[0])
        withdrawn = TvWatchSession.objects.get(user=self.user).ap_object_id
        self.take_back(self.episodes[0])

        quick_watch(self.user, self.episodes[0])

        run = TvWatchSession.objects.get(user=self.user)
        self.assertNotEqual(run.ap_object_id, withdrawn)
        self.assertIsNone(run.activity.deleted_at)

    def test_a_run_past_the_correction_window_keeps_its_post_when_emptied(self):
        quick_watch(self.user, self.episodes[0])
        long_ago = timezone.now() - CORRECTION_WINDOW - timedelta(minutes=1)
        TvWatchSession.objects.filter(user=self.user).update(opened_at=long_ago)
        # The hour runs from the last episode to arrive.
        TvWatch.objects.filter(user=self.user).update(created_at=long_ago)

        with self.captureOnCommitCallbacks(execute=True):
            destroyed(*TvWatch.objects.filter(user=self.user, episode=self.episodes[0]))

        # Kept, closed, as the one link to the post that still stands.
        self.assertIsNotNone(TvWatchSession.objects.get(user=self.user).closed_at)
        self.assertFalse(FediActivity.objects.filter(type="Delete").exists())

    def graded_out_of_its_run(self, episode):
        """Tick ``episode`` and grade it, which empties the run and leaves its post out."""
        quick_watch(self.user, episode)
        watch = TvWatch.objects.get(user=self.user, episode=episode)
        rewritten(watch, rating=4.0)
        leave_watch_session(watch)
        return TvWatchSession.objects.get(user=self.user)

    def test_a_run_emptied_by_a_grade_goes_when_that_viewing_is_taken_back_at_once(self):
        run = self.graded_out_of_its_run(self.episodes[0])
        published = run.activity

        self.take_back(self.episodes[0])

        published.refresh_from_db()
        self.assertEqual(published.type, "Delete")
        self.assertFalse(TvWatchSession.objects.filter(user=self.user).exists())

    def test_a_run_emptied_by_a_grade_and_past_the_window_keeps_its_post(self):
        run = self.graded_out_of_its_run(self.episodes[0])
        long_ago = timezone.now() - CORRECTION_WINDOW - timedelta(minutes=1)
        TvWatchSession.objects.filter(pk=run.pk).update(opened_at=long_ago)
        # The hour runs from the last episode to arrive.
        TvWatch.objects.filter(user=self.user).update(created_at=long_ago)

        self.take_back(self.episodes[0])

        run.refresh_from_db()
        self.assertIsNone(run.activity.deleted_at)

    def test_a_run_keeps_its_post_while_another_viewing_of_the_episode_stands(self):
        run = self.graded_out_of_its_run(self.episodes[0])
        rewatch = TvWatch.objects.create(
            user=self.user,
            episode=self.episodes[0],
            watched_date=timezone.now() - timedelta(days=60),
        )

        with self.captureOnCommitCallbacks(execute=True):
            rewatch.delete()

        run.refresh_from_db()
        self.assertIsNone(run.activity.deleted_at)

    def test_an_old_viewing_taken_back_asks_nothing_about_runs(self):
        old = TvWatch(
            user=self.user,
            episode=self.episodes[0],
            watched_date=timezone.now(),
            created_at=timezone.now() - CORRECTION_WINDOW - timedelta(minutes=1),
        )

        with self.assertNumQueries(0):
            runs.withdraw_run_emptied_by(old)

    def test_a_post_its_author_took_down_is_not_withdrawn_twice(self):
        quick_watch(self.user, self.episodes[0])
        run = TvWatchSession.objects.get(user=self.user)
        withdraw_note(self.user, run.activity, run.ap_object_id)
        run.activity.refresh_from_db()
        delete_id = run.activity.ap_id

        self.take_back(self.episodes[0])

        run.activity.refresh_from_db()
        self.assertEqual(run.activity.ap_id, delete_id)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class GradingAnEpisodeInItsEveningTests(TestCase):
    """Every path that grades an episode, not only the log form.

    The episode was still watched that evening, so it stays in the evening's post;
    what the member thought of it is a post of its own, a rating or a review, never
    a second "Watched".
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=2, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=4)
        cls.episodes = [
            TvEpisode.objects.create(
                season=cls.season,
                episode_number=n,
                air_date=timezone.localdate() - timedelta(days=30),
            )
            for n in (1, 2, 3, 4)
        ]

    def setUp(self):
        self.client.force_login(self.user)

    def test_the_pencil_on_an_episode_row_keeps_it_in_its_evening(self):
        for episode in self.episodes[:3]:
            quick_watch(self.user, episode)
        run = TvWatchSession.objects.get(user=self.user)

        set_watched(self.user, self.episodes[1], rating=5.0, review="the finest hour")

        watch = TvWatch.objects.get(user=self.user, episode=self.episodes[1])
        self.assertEqual(watch.session_id, run.pk)
        run.refresh_from_db()
        self.assertEqual(run.ticks.count(), 3)
        self.assertIn("Watched S01E01–E03 of", run.activity.payload["object"]["content"])
        own = watch.activity.payload["object"]
        self.assertTrue(own["content"].startswith("Reviewed "), own["content"])

    def test_the_same_episode_is_never_announced_watched_twice(self):
        for episode in self.episodes[:3]:
            quick_watch(self.user, episode)

        set_watched(self.user, self.episodes[1], rating=5.0)

        own = TvWatch.objects.get(user=self.user, episode=self.episodes[1]).activity
        self.assertEqual(own.payload["object"]["tv"]["post"], "rating")
        self.assertFalse(own.payload["object"]["content"].startswith("Watched"))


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
