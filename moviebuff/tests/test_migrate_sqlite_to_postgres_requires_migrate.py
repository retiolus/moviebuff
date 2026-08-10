import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_migrate_sqlite_to_postgres_requires_migration(tmp_path):
    target = tmp_path / "target.sqlite3"
    script = f"""
import os, sys, builtins
from pathlib import Path

sys.path.append(r"{PROJECT_ROOT}")
os.environ.setdefault('SECRET_KEY', 'test')
os.environ.setdefault('ALLOWED_HOSTS', 'testserver')
os.environ.setdefault('CSRF_TRUSTED_ORIGINS', 'https://testserver')
os.environ.setdefault('TMDB_API_KEY', 'test')
os.environ.setdefault('DOMAIN_NAME', 'example.com')
os.environ.setdefault('ACTIVITYPUB_DOMAIN', 'https://example.com')
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'moviebuff.settings')
os.environ['DATABASE_URL'] = 'sqlite:///{target}'

from django.conf import settings
settings.BASE_DIR = Path(r'{tmp_path}')
sqlite_path = settings.BASE_DIR / 'db.sqlite3'
sqlite_path.touch()

import django
django.setup()

from django.core.management import call_command, CommandError
builtins.input = lambda *args, **kwargs: 'n'
try:
    call_command('migrate_sqlite_to_postgres')
except CommandError:
    sys.exit(0)
else:
    sys.exit(1)
"""

    result = subprocess.run([sys.executable, "-c", script])
    assert result.returncode == 0

