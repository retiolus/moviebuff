"""A test that walks the migration history has to walk back to the head.

Three of them did not, and the bill landed on whoever wrote the next
``TransactionTestCase``: an ``OperationalError`` about a column added months ago,
in a test with nothing to do with any migration. Asserted here rather than by a
canary placed after them, because a canary would only work as long as the runner
kept ordering the suite the way it does today.
"""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from moviebuff.testing import put_the_schema_back

# Far enough back that several migrations, in more than one app, are left behind.
SOMEWHERE_IN_THE_PAST = [("movies", "0019_movie_genres")]


class PuttingTheSchemaBackTests(TransactionTestCase):
    def tearDown(self):
        put_the_schema_back()

    def head(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        return executor, executor.loader.graph.leaf_nodes()

    def test_the_database_ends_where_the_graph_does(self):
        executor, _leaves = self.head()
        executor.migrate(SOMEWHERE_IN_THE_PAST)

        put_the_schema_back()

        executor, leaves = self.head()
        self.assertEqual(executor.migration_plan(leaves), [])

    def test_a_column_added_after_that_point_is_there_again(self):
        executor, _leaves = self.head()
        executor.migrate(SOMEWHERE_IN_THE_PAST)

        put_the_schema_back()

        # The one the next TransactionTestCase fell over: added in movies.0030,
        # long after the point the history was rewound to.
        with connection.cursor() as cursor:
            columns = [
                row.name
                for row in connection.introspection.get_table_description(cursor, "movies_movie")
            ]
        self.assertIn("watch_providers", columns)
