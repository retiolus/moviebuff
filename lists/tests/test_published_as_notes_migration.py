"""Which lists ``lists.0006`` leaves to be news, and which it writes as records.

A list made before lists federated is published as a record the first time, so
the migration has to say which those are: every row already there, and every row
the code that predates the column inserts between ``migrate`` and the restart.
``makemigrations --check`` cannot catch a lost ``db_default``, since the model's
state would still match, so the rows are checked here.
"""

import datetime

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from moviebuff.testing import put_the_schema_back

BEFORE = [("lists", "0005_one_line_break_in_what_was_typed")]
AFTER = [("lists", "0006_lists_are_published_as_notes")]

LONG_AGO = datetime.datetime(2025, 1, 1, tzinfo=datetime.UTC)


class PublishedAsNotesMigrationTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        executor.loader.build_graph()
        old = executor.loader.project_state(BEFORE).apps
        self.owner = old.get_model("auth", "User").objects.create(username="ana")
        self.old_id = (
            old.get_model("lists", "List")
            .objects.create(owner=self.owner, title="Before", visibility="public")
            .pk
        )

    def tearDown(self):
        put_the_schema_back()

    def run_migration(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(AFTER)
        return executor.loader.project_state(AFTER).apps

    def test_lists_made_before_the_migration_are_not_news(self):
        apps = self.run_migration()

        made = apps.get_model("lists", "List").objects.get(pk=self.old_id)
        self.assertFalse(made.news)
        self.assertIsNone(made.note_updated_at)

    def test_a_row_written_without_the_column_is_not_news(self):
        apps = self.run_migration()
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO lists_list (owner_id, title, description, visibility, created_at, "
                "updated_at) VALUES (%s, %s, %s, %s, %s, %s)",
                [self.owner.pk, "Old code", "", "public", LONG_AGO, LONG_AGO],
            )

        written = apps.get_model("lists", "List").objects.get(title="Old code")
        self.assertFalse(written.news)

    def test_a_list_made_afterwards_is_news(self):
        apps = self.run_migration()

        made = apps.get_model("lists", "List").objects.create(
            owner_id=self.owner.pk, title="After", visibility="public"
        )
        self.assertTrue(apps.get_model("lists", "List").objects.get(pk=made.pk).news)
