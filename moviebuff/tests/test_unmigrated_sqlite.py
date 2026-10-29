"""A server pointed at PostgreSQL with a SQLite file still beside it refuses to start.

The refusal is :meth:`moviebuff.apps.MoviebuffConfig.ready`, so it happens during
``django.setup()`` — once, before anything else runs. No test method can watch it: by
the time one executes the app registry is already populated and ``ready`` is never
called again. So the startup is staged in a child interpreter, the only place where a
refusal to start can be seen happening rather than inferred.

Three things the child is given on purpose, each of them closing a way for this to pass
while proving nothing. ``DJANGO_ENV`` is handed to it instead of inherited, because
under any other value the settings module raises the same exception class for an unset
``CELERY_BROKER_URL`` (``moviebuff/settings.py:412``) and the test would be reading that
refusal. Its fake checkout holds exactly the files a case names, because the other half
of the contract is that an installation with no SQLite file at all — one that started on
PostgreSQL, or a code directory replaced on upgrade — starts without being asked for
anything. And the directory the guard actually read is printed back, because the child
mutates the settings *module* rather than ``django.conf``: that reaches the app registry
only for as long as nothing touches the lazy settings before the assignment, and a day
it stops reaching it is a day the refusal would be read from some other directory.

The child builds settings and stops. It dials nothing, and must not: it is a fresh
interpreter, outside the closed resolver the runner installs in this one
(``moviebuff/test_runner.py``), where AGENTS.md §10 holds by care alone.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from moviebuff.apps import refuse_unmigrated_sqlite

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# ``base`` stands in for a checkout and has to be a temporary directory: the file the
# child touches there is ``db.sqlite3``, and one of those written into the real
# checkout makes every later run against PostgreSQL refuse to start — for exactly the
# reason under test — until somebody deletes it by hand.
SCRIPT = """
import os, sys
from pathlib import Path

sys.path.append(r"{root}")

os.environ.setdefault('SECRET_KEY', 'test')
os.environ.setdefault('ALLOWED_HOSTS', 'testserver')
os.environ.setdefault('CSRF_TRUSTED_ORIGINS', 'https://testserver')
os.environ.setdefault('TMDB_API_KEY', 'test')
os.environ.setdefault('DOMAIN_NAME', 'example.com')
os.environ.setdefault('ACTIVITYPUB_DOMAIN', 'https://example.com')
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'moviebuff.settings')
os.environ['DATABASE_URL'] = 'postgres://user:pass@localhost:5432/dbname'

# Before anything has asked django.conf for a setting: the lazy settings copy their
# values out of this module the first time they are read, so a directory put here now
# is the one the app registry sees.
import moviebuff.settings as conf
conf.BASE_DIR = Path(r'{base}')

for name in {files!r}:
    (conf.BASE_DIR / name).touch()

import django
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
try:
    django.setup()
except ImproperlyConfigured as refused:
    print(settings.BASE_DIR)
    print(refused)
    sys.exit({refused})
print(settings.BASE_DIR)
"""

# Any other non-zero exit is the child dying of something else, which must not read as
# either outcome.
REFUSED = 3


class UnmigratedSqliteTests(SimpleTestCase):
    def _start(self, *files):
        where = Path(self.enterContext(tempfile.TemporaryDirectory()))
        script = SCRIPT.format(root=PROJECT_ROOT, base=where, files=files, refused=REFUSED)
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            env={**os.environ, "DJANGO_ENV": "test"},
            timeout=60,
        )
        told = result.stdout.decode()
        self.assertIn(str(where), told, result.stderr.decode())
        return result.returncode, told

    def test_ready_raises_for_unmigrated_sqlite(self):
        code, told = self._start("db.sqlite3")

        self.assertEqual(code, REFUSED)
        self.assertIn("SQLite database detected", told)

    def test_an_installation_that_never_had_sqlite_starts(self):
        code, told = self._start()

        self.assertEqual(code, 0, told)


class RefuseUnmigratedSqliteTests(SimpleTestCase):
    """The decision itself, without a child interpreter for every case."""

    POSTGRES = "django.db.backends.postgresql"

    def setUp(self):
        self.where = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _refuse(self, *, engine=POSTGRES, argv=("gunicorn",)):
        refuse_unmigrated_sqlite(engine=engine, base_dir=self.where, argv=list(argv))

    def test_postgres_beside_a_sqlite_file_is_refused(self):
        (self.where / "db.sqlite3").touch()

        with self.assertRaisesMessage(ImproperlyConfigured, "migrate_sqlite_to_postgres"):
            self._refuse()

    def test_postgres_with_no_sqlite_file_is_served(self):
        self._refuse()

    def test_the_backup_the_migration_leaves_is_not_mistaken_for_a_database(self):
        (self.where / "db.bak").touch()

        self._refuse()

    def test_the_commands_that_prepare_postgres_are_let_through(self):
        (self.where / "db.sqlite3").touch()

        for command in ("migrate", "migrate_sqlite_to_postgres"):
            with self.subTest(command=command):
                self._refuse(argv=("manage.py", command))

    def test_a_server_still_on_sqlite_is_served(self):
        (self.where / "db.sqlite3").touch()

        self._refuse(engine="django.db.backends.sqlite3")
