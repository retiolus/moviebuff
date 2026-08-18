import os
from pathlib import Path

import django
import psycopg
from django.core.management import call_command
from psycopg.errors import DuplicateDatabase

os.environ.setdefault('DJANGO_ENV', 'test')
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'moviebuff.settings')
os.environ.setdefault('DATABASE_URL', 'postgresql://postgres:postgres@localhost/moviebuff_test')
os.environ.setdefault('CELERY_BROKER_URL', 'redis://localhost:6379/0')
os.environ.setdefault('CELERY_RESULT_BACKEND', 'redis://localhost:6379/0')
os.environ.setdefault('CELERY_TASK_ALWAYS_EAGER', 'true')
os.environ.setdefault('TMDB_API_KEY', 'test')
os.environ.setdefault('ACTIVITYPUB_DOMAIN', 'https://example.com')
Path('db.bak').touch()

# Ensure PostgreSQL test database exists
try:
    with psycopg.connect('postgresql://postgres@localhost/postgres', autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute('CREATE DATABASE moviebuff_test')
except DuplicateDatabase:
    pass
except Exception:
    pass

django.setup()
call_command('migrate', run_syncdb=True, verbosity=0)
