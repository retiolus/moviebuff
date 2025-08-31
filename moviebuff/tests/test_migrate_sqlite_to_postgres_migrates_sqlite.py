import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("SECRET_KEY", "test")
os.environ.setdefault("ALLOWED_HOSTS", "testserver")
os.environ.setdefault("CSRF_TRUSTED_ORIGINS", "https://testserver")
os.environ.setdefault("TMDB_API_KEY", "test")
os.environ.setdefault("DOMAIN_NAME", "example.com")
os.environ.setdefault("ACTIVITYPUB_DOMAIN", "https://example.com")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "moviebuff.settings")

sys.path.append(str(Path(__file__).resolve().parents[2]))

from django.conf import settings
from django.core.management import call_command, CommandError
from django.db import connections
from django.db.utils import OperationalError
import django

django.setup()


def test_migrate_sqlite_to_postgres_runs_sqlite_migrations(tmp_path, monkeypatch):
    settings.BASE_DIR = tmp_path
    sqlite_path = tmp_path / "db.sqlite3"
    sqlite_path.touch()

    target_path = tmp_path / "target.sqlite3"
    base_config = settings.DATABASES["default"].copy()
    default_config = base_config.copy()
    default_config["NAME"] = str(target_path)
    settings.DATABASES["default"] = default_config
    connections.databases["default"] = default_config
    call_command("migrate", "contenttypes", database="default", verbosity=0)

    from moviebuff.management.commands import migrate_sqlite_to_postgres as mg

    called = {"count": 0}

    def fake_call_command(*args, **kwargs):
        if args[0] == "migrate" and kwargs.get("database") == "sqlite_source":
            called["count"] += 1
            raise OperationalError("boom")
        return call_command(*args, **kwargs)

    monkeypatch.setattr(mg, "call_command", fake_call_command)

    try:
        with pytest.raises(CommandError) as exc:
            call_command("migrate_sqlite_to_postgres")
    finally:
        settings.DATABASES["default"] = base_config
        connections.databases["default"] = base_config

    assert called["count"] == 1
    assert "migrate --database sqlite_source" in str(exc.value)

