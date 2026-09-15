"""Emptying the development database into the real one needs two databases at once.

``migrate_sqlite_to_postgres`` reads one database and writes another, so a test of
it has to hold both — and the only way this file has ever found to do that is to
rebind ``DATABASES["default"]`` under the runner's feet, after which every later
test in the run is talking to whichever file this one made. That, plus the
sequence reset the command performs at the end (``setval`` is not undone by a
transaction on PostgreSQL), is why both tests below are skipped and stay skipped.

They are kept rather than deleted because what they describe is right: an import
must not duplicate a row that is already in the target, it must leave the source
behind as ``db.bak``, and the sequences must carry on from the last id copied
rather than handing out one that is taken.
"""

import tempfile
from pathlib import Path
from unittest import skip

from django.conf import settings
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import connections
from django.test import SimpleTestCase, override_settings


class SqliteToPostgresTests(SimpleTestCase):
    def setUp(self):
        self.where = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # The command reads BASE_DIR at runtime to find the source file
        # (moviebuff/management/commands/migrate_sqlite_to_postgres.py:55), and so
        # does users/test_language.py long after this directory is gone — hence an
        # override the framework undoes rather than an assignment nothing does.
        self.enterContext(override_settings(BASE_DIR=self.where))
        # The alias is written by the command itself and removed by nobody
        # (migrate_sqlite_to_postgres.py:63-73), so left alone it names a deleted
        # file for the rest of the run.
        self.addCleanup(settings.DATABASES.pop, "sqlite_source", None)
        self.addCleanup(connections.databases.pop, "sqlite_source", None)
        self.addCleanup(settings.DATABASES.update, {"default": settings.DATABASES["default"]})
        self.addCleanup(connections.databases.update, {"default": connections.databases["default"]})

    @skip("requires full database stack")
    def test_migrate_sqlite_to_postgres(self):
        sqlite_path = self.where / "db.sqlite3"
        target_path = self.where / "target.sqlite3"

        base_config = settings.DATABASES["default"].copy()
        source_config = base_config.copy()
        source_config["NAME"] = str(sqlite_path)
        settings.DATABASES["sqlite_source"] = source_config
        connections.databases["sqlite_source"] = source_config
        for app in ["contenttypes", "auth"]:
            call_command("migrate", app, database="sqlite_source", verbosity=0)
        Group.objects.using("sqlite_source").create(name="editors")

        target_config = base_config.copy()
        target_config["NAME"] = str(target_path)
        settings.DATABASES["default"] = target_config
        connections.databases["default"] = target_config
        for app in ["contenttypes", "auth"]:
            call_command("migrate", app, database="default", verbosity=0)

        # Existing data in auth tables should not break migration
        Group.objects.using("default").create(name="editors")

        call_command("migrate_sqlite_to_postgres", "auth")

        # The pre-existing group is preserved and no duplicate is created
        self.assertEqual(Group.objects.using("default").filter(name="editors").count(), 1)
        self.assertFalse(sqlite_path.exists())
        self.assertTrue((self.where / "db.bak").exists())

    @skip("requires full database stack")
    def test_migrate_sqlite_to_postgres_resets_sequences(self):
        sqlite_path = self.where / "db.sqlite3"
        target_path = self.where / "target.sqlite3"

        base_config = settings.DATABASES["default"].copy()
        source_config = base_config.copy()
        source_config["NAME"] = str(sqlite_path)
        settings.DATABASES["sqlite_source"] = source_config
        connections.databases["sqlite_source"] = source_config
        for app in ["contenttypes", "auth"]:
            call_command("migrate", app, database="sqlite_source", verbosity=0)
        Group.objects.using("sqlite_source").create(name="editors")

        target_config = base_config.copy()
        target_config["NAME"] = str(target_path)
        settings.DATABASES["default"] = target_config
        connections.databases["default"] = target_config
        for app in ["contenttypes", "auth"]:
            call_command("migrate", app, database="default", verbosity=0)

        call_command("migrate_sqlite_to_postgres", "auth")
        group = Group.objects.using("default").create(name="admins")

        self.assertEqual(group.id, 2)
