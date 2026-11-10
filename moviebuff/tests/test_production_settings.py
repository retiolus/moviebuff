"""What settings make of the environment they are given.

No environment starts without being told which PostgreSQL database to use, a
directory left blank in a templated ``.env`` stays where it would be unset, and
a mail server's certificate is checked against another name only on this machine.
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
print(conf.CACHES["default"].get("LOCATION", ""))
print(conf.JELLYFIN_PLUGIN_DIR)
print(conf.EMAIL_BACKEND)
"""

ENVIRONMENTS = ("production", "development", "test")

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


class ProductionSettingsTests(SimpleTestCase):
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

    def test_no_environment_starts_without_a_database_url(self):
        for environment in ENVIRONMENTS:
            with self.subTest(environment):
                code, told = self._settings(DJANGO_ENV=environment)

                self.assertEqual(code, 3, told)
                self.assertIn("DATABASE_URL", told)

    def test_no_environment_starts_on_another_engine(self):
        for environment in ENVIRONMENTS:
            with self.subTest(environment):
                code, told = self._settings(
                    DJANGO_ENV=environment, DATABASE_URL="sqlite:///db.sqlite3"
                )

                self.assertEqual(code, 3, told)
                self.assertIn("PostgreSQL", told)

    def test_production_uses_the_database_it_is_given(self):
        code, told = self._settings(DATABASE_URL="postgres://user:pass@localhost:5432/db")

        self.assertEqual(code, 0, told)
        self.assertIn("postgresql", told)

    def test_a_directory_left_blank_stays_in_its_default_place(self):
        code, told = self._settings(
            DATABASE_URL="postgres://user:pass@localhost:5432/db",
            CACHE_DIR="",
            JELLYFIN_PLUGIN_DIR="",
        )

        self.assertEqual(code, 0, told)
        lines = told.splitlines()
        self.assertIn(str(PROJECT_ROOT / "cache"), lines)
        self.assertIn(str(PROJECT_ROOT / "jellyfin-plugin" / "dist"), lines)

    def test_a_certificate_name_is_taken_for_a_mail_server_on_this_machine(self):
        for host in ("127.0.0.1", "::1", "localhost"):
            with self.subTest(host):
                code, told = self._settings(
                    DATABASE_URL="postgres://user:pass@localhost:5432/db",
                    EMAIL_HOST=host,
                    EMAIL_TLS_SERVER_NAME="mail.example.com",
                )

                self.assertEqual(code, 0, told)
                self.assertIn("moviebuff.mail.EmailBackend", told.splitlines())

    def test_a_certificate_name_is_refused_for_any_other_mail_server(self):
        for host in ("smtp.example.org", "192.0.2.1", ""):
            with self.subTest(host):
                code, told = self._settings(
                    DATABASE_URL="postgres://user:pass@localhost:5432/db",
                    EMAIL_HOST=host,
                    EMAIL_TLS_SERVER_NAME="mail.example.com",
                )

                self.assertEqual(code, 3, told)
                self.assertIn("EMAIL_TLS_SERVER_NAME", told)

    def test_a_certificate_name_is_refused_where_no_certificate_is_asked_for(self):
        code, told = self._settings(
            DATABASE_URL="postgres://user:pass@localhost:5432/db",
            EMAIL_HOST="127.0.0.1",
            EMAIL_USE_TLS="False",
            EMAIL_TLS_SERVER_NAME="mail.example.com",
        )

        self.assertEqual(code, 3, told)
        self.assertIn("EMAIL_TLS_SERVER_NAME", told)
