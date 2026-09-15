"""The one command that can get a server off SQLite has to be able to start.

``MoviebuffConfig.ready`` refuses to boot a PostgreSQL server while an unmigrated
``db.sqlite3`` is still lying in ``BASE_DIR`` (``moviebuff/apps.py:19-24``). Taken
literally that would also refuse the command whose whole job is to empty that
file, so the check stands aside when ``migrate_sqlite_to_postgres`` is on the
command line. Nothing in this process can show that: the check runs once, inside
``django.setup()``, long before a test module is imported. So a child interpreter
is handed that argv and an unmigrated file, and its exit status is the answer.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# The environment lines belong to the child: they are what a server missing its
# `.env` needs before the settings module will import at all. Nothing catches the
# exception from `django.setup()` either — left to propagate, it lands on stderr,
# where a failed run can say which check refused instead of only a bare exit code.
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

sys.argv = ['manage.py', 'migrate_sqlite_to_postgres']

from django.conf import settings
settings.BASE_DIR = Path(r'{base}')
sqlite_path = settings.BASE_DIR / 'db.sqlite3'
sqlite_path.touch()

import django
django.setup()
"""


class ReadyCheckBypassTests(SimpleTestCase):
    def test_migrate_sqlite_to_postgres_bypasses_ready_check(self):
        # A temporary directory, never the checkout: a `db.sqlite3` written to the
        # repository root would make every later `manage.py test` refuse to start.
        where = Path(self.enterContext(tempfile.TemporaryDirectory()))
        script = SCRIPT.format(root=PROJECT_ROOT, base=where)

        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            # Said rather than inherited. Outside the test branch the settings
            # module demands a broker URL (`moviebuff/settings.py:412`), so a
            # child left to whatever the parent shell exported could exit
            # non-zero — or zero — for reasons that have nothing to do with the
            # check this is about.
            env={**os.environ, "DJANGO_ENV": "test"},
        )

        self.assertEqual(result.returncode, 0, result.stderr.decode())
