"""What ``lists.0002`` carries over from the lists the movies app used to keep.

It runs once, against databases nobody can inspect afterwards, and the tables it
reads are dropped right after it — so it is exercised rather than trusted.
"""

import datetime

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag

from moviebuff.testing import put_the_schema_back

BEFORE = [("movies", "0031_a_film_in_each_language"), ("lists", "0001_lists_of_films_and_series")]
AFTER = [("lists", "0002_carry_over_movie_lists")]

LONG_AGO = datetime.datetime(2025, 1, 1, tzinfo=datetime.UTC)


@tag("slow")
class CarryOverTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        executor.loader.build_graph()
        old = executor.loader.project_state(BEFORE).apps
        User = old.get_model("auth", "User")
        Movie = old.get_model("movies", "Movie")
        CustomWatchlist = old.get_model("movies", "CustomWatchlist")
        CustomWatchlistItem = old.get_model("movies", "CustomWatchlistItem")

        self.ana = User.objects.create(username="ana")
        self.bo = User.objects.create(username="bo")
        first, second = (Movie.objects.create(title=t) for t in ("First", "Second"))
        self.first, self.second = first.pk, second.pk
        old_list = CustomWatchlist.objects.create(
            name="Christmas", description="Every year", created_by=self.ana
        )
        CustomWatchlist.objects.filter(pk=old_list.pk).update(created_at=LONG_AGO)
        old_list.users.add(self.ana, self.bo)
        self.old_id = old_list.pk
        for movie in (second, first, second):
            CustomWatchlistItem.objects.create(watchlist=old_list, movie=movie, added_by=self.bo)

    def tearDown(self):
        put_the_schema_back()

    def run_migration(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(AFTER)
        return executor.loader.project_state(AFTER).apps

    def test_a_list_arrives_private_under_its_old_id(self):
        apps = self.run_migration()
        lst = apps.get_model("lists", "List").objects.get()
        self.assertEqual(lst.pk, self.old_id)
        self.assertEqual((lst.title, lst.description), ("Christmas", "Every year"))
        self.assertEqual(lst.owner_id, self.ana.pk)
        self.assertEqual(lst.visibility, "direct")
        self.assertEqual(lst.created_at, LONG_AGO)

    def test_the_other_accounts_on_it_arrive_as_editors(self):
        apps = self.run_migration()
        members = apps.get_model("lists", "ListMember").objects.all()
        self.assertEqual([(m.user_id, m.role) for m in members], [(self.bo.pk, "editor")])

    def test_entries_keep_the_order_they_were_added_in_once_each(self):
        apps = self.run_migration()
        entries = apps.get_model("lists", "ListEntry").objects.order_by("position")
        self.assertEqual([e.movie_id for e in entries], [self.second, self.first])
        self.assertEqual({e.added_by_id for e in entries}, {self.bo.pk})

    def test_a_list_made_afterwards_takes_a_fresh_id(self):
        apps = self.run_migration()
        List = apps.get_model("lists", "List")
        made = List.objects.create(owner_id=self.ana.pk, title="New", visibility="public")
        self.assertGreater(made.pk, self.old_id)
