"""Erasing an account, and what the shelves are allowed to say while it happens.

A member asking to be forgotten is the one request here with a law behind it, and
it used to fail outright. The shelf receivers turned every row the cascade
destroyed into a ``Delete`` — reaching for the note's activity, the actor whose
key would sign it and the followers it would go to, all of them leaving in the
same pass — so ``delete()`` raised and the account stayed. Nothing about the
withdrawal a member *does* make has changed, which is the other half of what is
tested here.

What the peers are told is one sentence about the account rather than a hundred
about its posts; that half lives in ``fedi/tests/test_farewell.py``.
"""

from contextlib import contextmanager
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity, FediActor, FediFarewell, FediFollower
from lists.models import List
from movies.models import Movie, Watched, Watchlist
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchSession
from tv.services.progress import set_progress
from tv.services.viewings import quick_watch
from tv.services.watchlist import set_watchlist
from users.services import erase_account

User = get_user_model()


def a_member(username):
    """A member with an accepted follower, so a withdrawal would have somewhere to go."""
    user = User.objects.create_user(username, password="watched-everything")
    FediFollower.objects.create(
        actor=FediActor.objects.get(user=user),
        remote_actor_id="https://remote.example/users/fan",
        inbox="https://remote.example/users/fan/inbox",
        state=FediFollower.ACCEPTED,
    )
    return user


def a_series():
    show = TvShow.objects.create(tmdb_id=99, title="Twin Peaks", overview="")
    season = TvSeason.objects.create(show=show, season_number=1, name="Season 1")
    episodes = [
        TvEpisode.objects.create(
            season=season,
            episode_number=number,
            name=f"Episode {number}",
            air_date=timezone.now().date(),
        )
        for number in (1, 2)
    ]
    return show, episodes


@contextmanager
def nothing_leaves():
    """Let what is queued be queued, and let none of it reach for the network.

    Wrap the ``captureOnCommitCallbacks`` *inside* this, never the other way
    round: a context manager exits before the ones around it, so a capture on the
    outside runs its callbacks after this has been lifted — and the suite posts
    to a real host.
    """
    with (
        patch("fedi.tasks.deliver_activity.delay"),
        patch("fedi.tasks.deliver_farewell.delay"),
    ):
        yield


class ErasingAnAccountTests(TestCase):
    """The whole cascade, and what it queues for the commit that follows it."""

    @classmethod
    def setUpTestData(cls):
        # The note a shelf raises is deduplicated through the cache, which no test
        # rolls back — and the ids it keys on repeat from one test to the next.
        cls.user = a_member("keeper")
        cls.movie = Movie.objects.create(tmdb_id=7, title="Stalker", overview="")
        cls.show, cls.episodes = a_series()

    def setUp(self):
        with nothing_leaves(), self.captureOnCommitCallbacks(execute=True):
            Watched.objects.create(
                user=self.user, movie=self.movie, watched_date=timezone.now(), rating=4.0
            )
            Watchlist.objects.create(user=self.user, movie=self.movie)
            set_watchlist(self.user, self.show)
            set_progress(self.user, self.show, TvProgress.WATCHING)
            for episode in self.episodes:
                quick_watch(self.user, episode)

    def test_an_account_with_published_entries_can_be_erased(self):
        with nothing_leaves(), self.captureOnCommitCallbacks(execute=True):
            self.user.delete()

        self.assertFalse(User.objects.filter(username="keeper").exists())
        self.assertFalse(FediActor.objects.exists())
        self.assertFalse(FediActivity.objects.exists())
        self.assertFalse(Watched.all_viewings.exists())
        self.assertFalse(TvWatch.all_viewings.exists())
        self.assertFalse(TvWatchSession.objects.exists())

    def test_the_shelves_withdraw_nothing_on_the_way_out(self):
        """Not one post is unsaid: the account leaves in a single sentence.

        A withdrawal per shelf row would be signed by a key being destroyed as
        each one is queued. What the followers get instead is one ``Delete`` of
        the actor, written before the cascade — ``fedi.services.farewell``.
        """
        with (
            patch("movies.signals.enqueue_fanout") as films,
            patch("tv.signals.enqueue_fanout") as series,
            patch("fedi.services.notes.enqueue_fanout") as withdrawals,
            nothing_leaves(),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.user.delete()

        films.assert_not_called()
        series.assert_not_called()
        withdrawals.assert_not_called()
        self.assertEqual(FediFarewell.objects.count(), 1)


class ErasingWhileTheSweepPublishesTests(TestCase):
    """The erasure holds the member's lists before it reads what to delete.

    The race itself needs two connections and row locks: see
    ``lists.tests.test_list_locking``.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = a_member("keeper")
        List.objects.create(owner=cls.user, title="Comfort", visibility="public")

    def test_the_lists_are_held_before_the_posts_are_read(self):
        with (
            nothing_leaves(),
            self.captureOnCommitCallbacks(execute=True),
            CaptureQueriesContext(connection) as queries,
        ):
            erase_account(self.user)

        statements = [query["sql"] for query in queries]
        held = next(i for i, sql in enumerate(statements) if 'FROM "lists_list" ' in sql)
        read = next(i for i, sql in enumerate(statements) if 'FROM "fedi_fediactivity"' in sql)
        self.assertLess(held, read)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())

    def test_the_admin_erases_through_the_same_door(self):
        root = User.objects.create_superuser("root", password="pass-for-tests")
        self.client.force_login(root)
        other = a_member("other")
        meta = User._meta

        with patch("users.admin.erase_account", wraps=erase_account) as erased, nothing_leaves():
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(
                    reverse(f"admin:{meta.app_label}_{meta.model_name}_delete", args=[other.pk]),
                    {"post": "yes"},
                )
                self.client.post(
                    reverse(f"admin:{meta.app_label}_{meta.model_name}_changelist"),
                    {
                        "action": "delete_selected",
                        "_selected_action": [self.user.pk],
                        "post": "yes",
                    },
                )

        erased_names = [call.args[0].username for call in erased.call_args_list]
        self.assertEqual(erased_names, ["other", "keeper"])
        self.assertFalse(User.objects.filter(username__in=erased_names).exists())


class TakingOneRowBackTests(TestCase):
    """The withdrawal a member actually makes, which the guard has to leave alone."""

    @classmethod
    def setUpTestData(cls):
        cls.user = a_member("keeper")
        cls.movie = Movie.objects.create(tmdb_id=7, title="Stalker", overview="")
        cls.show, _episodes = a_series()

    @contextmanager
    def committed(self):
        """Run what the receivers queue for after the commit, as a real request would."""
        with nothing_leaves(), self.captureOnCommitCallbacks(execute=True):
            yield

    def a_viewing(self):
        with self.committed():
            return Watched.objects.create(
                user=self.user, movie=self.movie, watched_date=timezone.now(), rating=4.0
            )

    def test_destroying_a_viewing_still_withdraws_its_note(self):
        entry = self.a_viewing()
        with self.committed():
            entry.delete()

        self.assertEqual(FediActivity.objects.get(pk=entry.activity_id).type, "Delete")

    def test_a_queryset_of_viewings_still_withdraws_their_notes(self):
        entry = self.a_viewing()
        with self.committed():
            Watched.all_viewings.filter(pk=entry.pk).delete()

        self.assertEqual(FediActivity.objects.get(pk=entry.activity_id).type, "Delete")

    def test_destroying_a_list_entry_still_withdraws_its_note(self):
        with self.committed():
            entry = Watchlist.objects.create(user=self.user, movie=self.movie)
        note_id = entry.ap_object_id
        with self.committed():
            entry.delete()

        self.assertEqual(FediActivity.objects.get(payload__object=note_id).type, "Delete")

    def test_destroying_a_series_list_entry_still_withdraws_its_note(self):
        with self.committed():
            entry = set_watchlist(self.user, self.show)
        activity_id = entry.activity_id
        with self.committed():
            entry.delete()

        self.assertEqual(FediActivity.objects.get(pk=activity_id).type, "Delete")
