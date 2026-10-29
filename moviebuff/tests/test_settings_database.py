"""Production refuses to start without being told which database to use.

Settings are read once per interpreter, so each case builds them in a child of
its own. The child never reads a ``.env``: one beside the checkout would hand
it a ``DATABASE_URL`` and the refusal would never be reached.
"""

import os
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase

PROJECT_ROOT = Path(__file__).resolve().parents[2]

SCRIPT = """
import sys
sys.path.insert(0, {root!r})
import environ
environ.Env.read_env = staticmethod(lambda *args, **kwargs: None)
from django.core.exceptions import ImproperlyConfigured
try:
    import moviebuff.settings as conf
except ImproperlyConfigured as refused:
    print(refused)
    sys.exit(3)
print(conf.DATABASES["default"]["ENGINE"])
"""

PRODUCTION = {
    "DJANGO_ENV": "production",
    "SECRET_KEY": "test",
    "ALLOWED_HOSTS": "example.com",
    "CSRF_TRUSTED_ORIGINS": "https://example.com",
    "TMDB_API_KEY": "test",
    "DOMAIN_NAME": "example.com",
    "ACTIVITYPUB_DOMAIN": "https://example.com",
    "CELERY_BROKER_URL": "memory://",
}


class ProductionDatabaseTests(SimpleTestCase):
    def _settings(self, **env):
        # Only what is named here: an inherited DATABASE_URL would decide the case.
        given = {"PATH": os.environ.get("PATH", ""), **PRODUCTION, **env}
        result = subprocess.run(
            [sys.executable, "-c", SCRIPT.format(root=str(PROJECT_ROOT))],
            capture_output=True,
            env=given,
            timeout=60,
        )
        return result.returncode, result.stdout.decode() + result.stderr.decode()

    def test_production_without_a_database_url_refuses_to_start(self):
        code, told = self._settings()

        self.assertEqual(code, 3, told)
        self.assertIn("DATABASE_URL", told)

    def test_production_uses_the_database_it_is_given(self):
        code, told = self._settings(DATABASE_URL="postgres://user:pass@localhost:5432/db")

        self.assertEqual(code, 0, told)
        self.assertIn("postgresql", told)

    def test_development_still_falls_back_to_sqlite(self):
        code, told = self._settings(DJANGO_ENV="development")

        self.assertEqual(code, 0, told)
        self.assertIn("sqlite3", told)
