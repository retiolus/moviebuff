"""What ``movies.0026`` finds, and what it leaves alone.

A backfill runs once against a database nobody can inspect afterwards, so it is
exercised rather than trusted.
"""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

BEFORE = [("movies", "0025_watchlist_ap_object_id")]
AFTER = [("movies", "0026_backfill_watchlist_note_addresses")]

NOTE = "https://example.com/notes/1f0c"
OTHER_NOTE = "https://example.com/notes/9ab2"


class BackfillWatchlistNoteAddressesTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        executor.loader.build_graph()
        self.old_apps = executor.loader.project_state(BEFORE).apps
        self.user = self.old_apps.get_model("auth", "User").objects.create(username="keeper")
        self.actor = self.old_apps.get_model("fedi", "FediActor").objects.create(
            user_id=self.user.id,
            actor_id="https://example.com/users/keeper",
            inbox_url="https://example.com/users/keeper/inbox",
            outbox_url="https://example.com/users/keeper/outbox",
            followers_url="https://example.com/users/keeper/followers",
            following_url="https://example.com/users/keeper/following",
        )
        self.movie = self.old_apps.get_model("movies", "Movie").objects.create(
            tmdb_id=7, title="Stalker", overview="", tmdb_poster_path=""
        )

    def tearDown(self):
        # Leave the database where every other test expects to find it.
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(AFTER)

    def run_migration(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(AFTER)
        return executor.loader.project_state(AFTER).apps

    def note(self, note_id, obj):
        self.old_apps.get_model("fedi", "FediActivity").objects.create(
            actor_id=self.actor.id,
            ap_id=f"{note_id}/activity",
            type="Create",
            payload={"type": "Create", "object": {"id": note_id, **obj}},
        )

    def listed(self, **kwargs):
        return self.old_apps.get_model("movies", "Watchlist").objects.create(
            user_id=self.user.id, movie_id=self.movie.id, **kwargs
        )

    def address_now(self, row):
        Watchlist = self.run_migration().get_model("movies", "Watchlist")
        return Watchlist.objects.get(pk=row.pk).ap_object_id

    def test_a_note_saying_what_it_records_is_found(self):
        self.note(
            NOTE,
            {
                "movieAction": "watchlist",
                "tag": [{"href": f"https://example.com/movies/details/{self.movie.id}/"}],
            },
        )
        row = self.listed()
        self.assertEqual(self.address_now(row), NOTE)

    def test_a_note_from_before_that_field_is_read_from_its_sentence(self):
        self.note(
            NOTE,
            {
                "content": (
                    f'Added <a href="https://example.com/movies/details/{self.movie.id}/">'
                    "Stalker</a> to watchlist"
                )
            },
        )
        row = self.listed()
        self.assertEqual(self.address_now(row), NOTE)

    def test_the_addition_that_stands_is_the_one_the_row_gets(self):
        tag = [{"href": f"https://example.com/movies/details/{self.movie.id}/"}]
        self.note(OTHER_NOTE, {"movieAction": "watchlist", "tag": tag})
        self.note(NOTE, {"movieAction": "watchlist", "tag": tag})
        row = self.listed()
        self.assertEqual(self.address_now(row), NOTE)

    def test_a_viewing_of_the_same_film_is_not_its_watchlist_note(self):
        self.note(
            NOTE,
            {
                "movieAction": "watched",
                "tag": [{"href": f"https://example.com/movies/details/{self.movie.id}/"}],
            },
        )
        row = self.listed()
        self.assertEqual(self.address_now(row), "")

    def test_an_address_already_kept_is_left_where_it_is(self):
        self.note(
            NOTE,
            {
                "movieAction": "watchlist",
                "tag": [{"href": f"https://example.com/movies/details/{self.movie.id}/"}],
            },
        )
        row = self.listed(ap_object_id=OTHER_NOTE)
        self.assertEqual(self.address_now(row), OTHER_NOTE)
