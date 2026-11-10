"""A test that walks the migration history has to walk back to the head.

Three of them did not, and the bill landed on whoever wrote the next
``TransactionTestCase``: an ``OperationalError`` about a column added months ago,
in a test with nothing to do with any migration. Asserted here rather than by a
canary placed after them, because a canary would only work as long as the runner
kept ordering the suite the way it does today.

So: that the helper walks back, below, and that every test which walks the
history goes through it, further down. The second half is the one that holds the
first to anything. ``put_the_schema_back`` is correct and unused if a class
rewinds by hand or forgets the way out altogether, and the run says nothing
either way — the bill is always presented to somebody else's test.
"""

import ast
from pathlib import Path

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase, tag

from moviebuff.testing import put_the_schema_back

# Far enough back that several migrations, in more than one app, are left behind.
SOMEWHERE_IN_THE_PAST = [("movies", "0019_movie_genres")]


@tag("slow")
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


ROOT = Path(__file__).resolve().parents[2]

# The two names the rule is written in. A class that drives the executor is one
# that moves the schema; the helper is the only way back that leaves no later
# migration unapplied.
EXECUTOR = "MigrationExecutor"
RESTORE = "put_the_schema_back"

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _test_sources():
    """Yield ``(path relative to the repository, parsed source)`` per test module."""
    for path in sorted(ROOT.rglob("test*.py")):
        relative = path.relative_to(ROOT)
        if any(part.startswith(".") for part in relative.parts):
            continue
        yield relative, ast.parse(path.read_text(encoding="utf-8"))


def _name_of(node) -> str:
    """Return the trailing name of a reference, attribute or plain."""
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _calls(node, name) -> bool:
    return any(
        isinstance(child, ast.Call) and _name_of(child.func) == name for child in ast.walk(node)
    )


def _mentions(tree, name) -> bool:
    return any(isinstance(node, ast.Name) and node.id == name for node in ast.walk(tree))


def _comes_back(node: ast.ClassDef) -> bool:
    """Whether the class puts the schema back however a test in it ends.

    Called from a test method it would be skipped by the first failure, and the
    schema left behind is then the cost of an unrelated assertion going red.
    ``tearDown`` and ``addCleanup`` are the two hooks the runner honours either
    way, so the call has to be reachable from one of them.
    """
    restoring = {
        child.name for child in node.body if isinstance(child, FUNCTIONS) and _calls(child, RESTORE)
    }
    if "tearDown" in restoring:
        return True
    return any(
        _name_of(argument) in restoring
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and _name_of(call.func) == "addCleanup"
        for argument in call.args
    )


class EveryHistoryWalkComesBackTests(SimpleTestCase):
    def test_a_class_that_moves_the_schema_puts_it_back(self):
        adrift = [
            f"{relative}:{node.lineno} {node.name}"
            for relative, tree in _test_sources()
            if _mentions(tree, EXECUTOR)
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and _calls(node, "migrate") and not _comes_back(node)
        ]

        self.assertEqual(
            adrift,
            [],
            f"A class that migrates the database has to call {RESTORE} from tearDown "
            "or addCleanup, or it hands the next TransactionTestCase a schema from "
            "before its own columns existed.",
        )
