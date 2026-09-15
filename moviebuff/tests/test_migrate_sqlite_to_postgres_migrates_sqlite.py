"""A source database that cannot be migrated is said out loud, not half-copied.

``migrate_sqlite_to_postgres`` brings up a second alias, ``sqlite_source``, and runs
the migrations on it before it copies a single row. When that step fails there is
nothing the command can usefully do on its own, so it stops and names the command to
run by hand — and that refusal is the whole of what is checked here.

The copy itself is not, because it needs two real databases at once; it lives,
skipped, in :mod:`moviebuff.tests.test_migrate_sqlite_to_postgres`. So nothing below
rebinds ``DATABASES["default"]``. This file used to, and it bought nothing: the
default connection is built by the runner long before, and ``connections["default"]``
hands back that cached object whatever the settings dictionary says afterwards — so
the rebinding aimed a real ``migrate`` at the live test database while leaving the
rest of the suite pointed at a file in a directory deleted on the way out. The real
database already carries ``django_migrations``, which is all the command looks for.
"""

import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import connections
from django.db.utils import OperationalError
from django.test import TestCase, override_settings

from moviebuff.management.commands import migrate_sqlite_to_postgres as mg


class SqliteSourceMigrationTests(TestCase):
    def setUp(self):
        self.where = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # The command refuses outright with no source file to read
        # (migrate_sqlite_to_postgres.py:55-57), and it looks for it under BASE_DIR.
        # Overriding that rather than assigning it matters: users/test_language.py
        # reads BASE_DIR at runtime too, long after this directory is gone, and only
        # an override is undone whatever happens here.
        (self.where / "db.sqlite3").touch()
        self.enterContext(override_settings(BASE_DIR=self.where))
        # The alias is written by the command (migrate_sqlite_to_postgres.py:63-73)
        # and removed by nobody, so left alone it names a deleted file for the rest
        # of the run. The two names are one dictionary today; popping both is cheap
        # and says which readers are meant to stop seeing it.
        self.addCleanup(settings.DATABASES.pop, "sqlite_source", None)
        self.addCleanup(connections.databases.pop, "sqlite_source", None)

    def test_runs_the_migrations_on_the_sqlite_source(self):
        # Every call_command the command makes is refused, not only the one being
        # provoked: letting the others through would run a real migrate against the
        # live test database rather than the temporary file this is about.
        migrating = self.enterContext(
            patch.object(mg, "call_command", side_effect=OperationalError("boom"))
        )

        with self.assertRaises(CommandError) as refused:
            # The command echoes the target URL, credentials and all, before it
            # fails, so it is handed somewhere other than the run's own output.
            call_command("migrate_sqlite_to_postgres", stdout=StringIO())

        migrating.assert_called_once_with("migrate", database="sqlite_source")
        self.assertIn("migrate --database sqlite_source", str(refused.exception))
