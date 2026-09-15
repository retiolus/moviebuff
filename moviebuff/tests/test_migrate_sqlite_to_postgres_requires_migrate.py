"""A target that has never been migrated is refused before a single row moves.

When ``django_migrations`` is missing from the destination,
``migrate_sqlite_to_postgres`` offers to run the migrations first; an answer of
no has to stop the command rather than let it copy rows into an empty schema.
Neither half of that can be watched from inside the suite: the destination is
read out of ``DATABASE_URL`` when the settings load, and the offer is made on
standard input. So the proof is a child interpreter pointed at an empty SQLite
file with ``input`` stubbed to say no, which must come back having raised
``CommandError`` rather than having exited on its own.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# The child records that it was asked. Of the four refusals the command can
# raise, only the unmigrated-destination one prompts
# (moviebuff/management/commands/migrate_sqlite_to_postgres.py:41), so a
# prompt is what tells this refusal apart from a broken premise — an exit of 2
# means "refused, but not for the reason under test", and the message that
# explains it comes back on stderr.
SCRIPT = """
import os, sys, builtins
from pathlib import Path

sys.path.append(r"{root}")
os.environ.setdefault('SECRET_KEY', 'test')
os.environ.setdefault('ALLOWED_HOSTS', 'testserver')
os.environ.setdefault('CSRF_TRUSTED_ORIGINS', 'https://testserver')
os.environ.setdefault('TMDB_API_KEY', 'test')
os.environ.setdefault('DOMAIN_NAME', 'example.com')
os.environ.setdefault('ACTIVITYPUB_DOMAIN', 'https://example.com')
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'moviebuff.settings')
os.environ['DATABASE_URL'] = 'sqlite:///{target}'

from django.conf import settings
settings.BASE_DIR = Path(r'{base}')
sqlite_path = settings.BASE_DIR / 'db.sqlite3'
sqlite_path.touch()

import django
django.setup()

from django.core.management import call_command, CommandError

prompted = []


def say_no(*args, **kwargs):
    prompted.append(args)
    return 'n'


builtins.input = say_no
try:
    call_command('migrate_sqlite_to_postgres')
except CommandError as refusal:
    print(refusal, file=sys.stderr)
    sys.exit(0 if prompted else 2)
else:
    sys.exit(1)
"""


class MigrateFirstTests(SimpleTestCase):
    def test_migrate_sqlite_to_postgres_requires_migration(self):
        where = Path(self.enterContext(tempfile.TemporaryDirectory()))
        script = SCRIPT.format(root=PROJECT_ROOT, base=where, target=where / "target.sqlite3")

        # The environment is handed over rather than inherited: under any
        # DJANGO_ENV but "test" the settings module refuses to load for want of
        # a broker (moviebuff/settings.py:412), and the child would then exit
        # non-zero without ever reaching the command — or worse, exit for that
        # reason while looking like the refusal being tested.
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            env={**os.environ, "DJANGO_ENV": "test"},
        )

        self.assertEqual(result.returncode, 0, result.stderr.decode())
