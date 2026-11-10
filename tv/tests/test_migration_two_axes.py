"""The shelf split must carry the rows across, not just the columns.

``tv.0010`` pulls one table into two while a member's real standings are sitting
in it, and the dev mirror applies a migration within the second of it being
written — so the data step is exercised here against rows, not only against the
empty database the rest of the suite migrates.

What it has to get right: an intention keeps the note it published (the row moves,
the ``FediActivity`` moves with it, and nothing is unsaid on anybody's server), a
fact stays where it is, the day the member spoke is the day carried over rather
than the day of the migration, and a standing filed against an episode — which no
interface ever offered and no column will hold — goes without taking anything else
with it.
"""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase, tag
from django.utils import timezone

from moviebuff.testing import put_the_schema_back

BEFORE = ("tv", "0009_tvalias")
AFTER = ("tv", "0010_tv_watchlist_and_progress")


@tag("slow")
class ShelfSplitMigrationTests(TransactionTestCase):
    # The migration itself is the subject, so this walks the real history rather
    # than starting from the state the runner already migrated to. It leaves the
    # database back at the head on the way out, or every test that runs after it
    # would meet a schema from before the split.
    def setUp(self):
        self.executor = MigrationExecutor(connection)
        self.executor.migrate([BEFORE])
        self.executor.loader.build_graph()
        self.old = self.executor.loader.project_state([BEFORE]).apps
        self.addCleanup(self._restore)

    def _restore(self):
        put_the_schema_back()

    def _migrate(self):
        executor = MigrationExecutor(connection)
        executor.migrate([AFTER])
        executor.loader.build_graph()
        return executor.loader.project_state([AFTER]).apps

    def _fixtures(self):
        User = self.old.get_model("auth", "User")
        TvShow = self.old.get_model("tv", "TvShow")
        TvSeason = self.old.get_model("tv", "TvSeason")
        TvEpisode = self.old.get_model("tv", "TvEpisode")
        user = User.objects.create(username="mira")
        show = TvShow.objects.create(tmdb_id=4242, title="The Leftovers")
        season = TvSeason.objects.create(show=show, season_number=1, episode_count=10)
        episode = TvEpisode.objects.create(season=season, episode_number=1)
        return user, show, season, episode

    def test_an_intention_moves_across_and_keeps_the_note_it_published(self):
        user, show, _season, _episode = self._fixtures()
        TvShelf = self.old.get_model("tv", "TvShelf")
        # Rewinding ``tv`` also rewinds every ``fedi`` migration that leans on a
        # later one, so ``fedi`` is read as the database holds it: the real models
        # would write a column a later migration adds.
        held = self.executor.loader.project_state(
            list(MigrationRecorder(connection).applied_migrations())
        ).apps
        FediActor = held.get_model("fedi", "FediActor")
        FediActivity = held.get_model("fedi", "FediActivity")

        actor = FediActor.objects.create(
            # By id: each set of historical models will only be handed its own User.
            user_id=user.pk,
            actor_id="https://example.com/users/mira",
            inbox_url="https://example.com/users/mira/inbox",
            outbox_url="https://example.com/users/mira/outbox",
            followers_url="https://example.com/users/mira/followers",
            following_url="https://example.com/users/mira/following",
        )
        activity = FediActivity.objects.create(
            actor=actor, ap_id="https://example.com/activities/1", type="Create", payload={}
        )
        said_on = timezone.now() - timezone.timedelta(days=200)
        row = TvShelf.objects.create(
            user=user,
            show=show,
            state="watchlist",
            ap_object_id="https://example.com/notes/abc",
            # By id, not by instance: the historical TvShelf will only accept the
            # historical FediActivity class, and the row is what matters here.
            activity_id=activity.pk,
        )
        # ``created_at`` is auto_now_add, so the day it was really said is written
        # back rather than passed in.
        TvShelf.objects.filter(pk=row.pk).update(created_at=said_on)

        new = self._migrate()
        entries = new.get_model("tv", "TvWatchlist").objects.all()
        self.assertEqual(entries.count(), 1)
        entry = entries.get()
        self.assertEqual(entry.show_id, show.pk)
        self.assertEqual(entry.ap_object_id, "https://example.com/notes/abc")
        self.assertEqual(entry.activity_id, activity.pk)
        # The day the member said it, not the day the column was created.
        self.assertEqual(entry.added_date, said_on)
        # And it is no longer a fact about how far they got.
        self.assertFalse(new.get_model("tv", "TvProgress").objects.exists())

    def test_a_fact_stays_a_fact(self):
        user, show, season, _episode = self._fixtures()
        TvShelf = self.old.get_model("tv", "TvShelf")
        TvShelf.objects.create(user=user, show=show, state="watched")
        TvShelf.objects.create(user=user, season=season, state="watching")

        new = self._migrate()
        rows = new.get_model("tv", "TvProgress").objects.order_by("state")
        self.assertEqual(
            [(r.show_id, r.season_id, r.state) for r in rows],
            [(show.pk, None, "watched"), (None, season.pk, "watching")],
        )
        self.assertFalse(new.get_model("tv", "TvWatchlist").objects.exists())

    def test_a_standing_filed_against_an_episode_goes_quietly(self):
        user, show, _season, episode = self._fixtures()
        TvShelf = self.old.get_model("tv", "TvShelf")
        # Only a raw POST or an old import could have written one; there is no
        # column left to hold it, and the viewing under it already says it was seen.
        TvShelf.objects.create(user=user, episode=episode, state="watched")
        TvShelf.objects.create(user=user, show=show, state="watched")

        new = self._migrate()
        rows = new.get_model("tv", "TvProgress").objects.all()
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().show_id, show.pk)

    def test_an_episode_on_a_watchlist_takes_nothing_with_it(self):
        user, show, _season, episode = self._fixtures()
        TvShelf = self.old.get_model("tv", "TvShelf")
        TvShelf.objects.create(user=user, episode=episode, state="watchlist")
        TvShelf.objects.create(user=user, show=show, state="watchlist")

        new = self._migrate()
        entries = new.get_model("tv", "TvWatchlist").objects.all()
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries.get().show_id, show.pk)
