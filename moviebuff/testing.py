"""What the test suite needs and no view does. Imported by tests, never by the app."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor


def put_the_schema_back():
    """Migrate the test database back to the head of the graph.

    A test that walks the real history to exercise one migration has to undo that
    walk, and the head is the only target that does it. Migrating back to the
    migration under test leaves every later one unapplied — and since Django runs
    all the ``TransactionTestCase``\\ s together at the end of a suite, what pays
    for it is not the test that moved the schema but the next one written after
    it, which fails on a column that has existed for months.

    Written once here because the three tests that walk the history each named
    their own target, which is how all three came to leave the schema behind.
    """
    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(executor.loader.graph.leaf_nodes())
