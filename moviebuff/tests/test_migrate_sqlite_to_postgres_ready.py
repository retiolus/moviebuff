import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_migrate_sqlite_to_postgres_bypasses_ready_check(tmp_path):
    script = f"""
import os, sys
from pathlib import Path

sys.path.append(r"{PROJECT_ROOT}")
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
settings.BASE_DIR = Path(r'{tmp_path}')
sqlite_path = settings.BASE_DIR / 'db.sqlite3'
sqlite_path.touch()

import django
try:
    django.setup()
except Exception:
    sys.exit(1)
else:
    sys.exit(0)
"""

    result = subprocess.run([sys.executable, "-c", script])
    assert result.returncode == 0

