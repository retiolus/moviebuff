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
refusal. Its fake checkout holds the ``db.bak`` sentinel as well as ``db.sqlite3``,
because the guard also refuses when the sentinel is missing (``moviebuff/apps.py:21``)
and only the SQLite file is the subject here. And the directory the guard actually read
is printed back, because the child mutates the settings *module* rather than
``django.conf``: that reaches the app registry only for as long as nothing touches the
lazy settings before the assignment, and a day it stops reaching it is a day this test
would still pass, on the sentinel that is not there in a checkout either.

The child builds settings and stops. It dials nothing, and must not: it is a fresh
interpreter, outside the closed resolver the runner installs in this one
(``moviebuff/test_runner.py``), where AGENTS.md §10 holds by care alone.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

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

sqlite_path = conf.BASE_DIR / 'db.sqlite3'
sqlite_path.touch()
sqlite_path.with_suffix('.bak').touch()

import django
from django.core.exceptions import ImproperlyConfigured
try:
    django.setup()
except ImproperlyConfigured as refused:
    from django.conf import settings
    print(settings.BASE_DIR)
    print(refused)
    sys.exit(0)
else:
    sys.exit(1)
"""


class UnmigratedSqliteTests(SimpleTestCase):
    def test_ready_raises_for_unmigrated_sqlite(self):
        where = Path(self.enterContext(tempfile.TemporaryDirectory()))
        script = SCRIPT.format(root=PROJECT_ROOT, base=where)

        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            env={**os.environ, "DJANGO_ENV": "test"},
        )

        # An exit code says a child died, never what it died of, and here the reason is
        # the assertion: the child's stderr is the only thing that can explain a 1.
        self.assertEqual(result.returncode, 0, result.stderr.decode())

        told = result.stdout.decode()
        self.assertIn("SQLite database detected", told)
        self.assertIn(str(where), told, "the guard read some other directory's files")
