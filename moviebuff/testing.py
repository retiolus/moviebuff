"""What the test suite needs and no view does. Imported by tests, never by the app."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor


def put_the_schema_back():
    """Migrate the test database back to the head of the graph.

    Stopping at the migration under test leaves later ones unapplied for the next test.
    """
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(executor.loader.graph.leaf_nodes())
