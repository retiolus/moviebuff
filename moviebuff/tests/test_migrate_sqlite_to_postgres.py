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

import django
from django.conf import settings
from django.core.management import call_command
from django.db import connections

django.setup()
from django.contrib.auth.models import Group  # noqa: E402 — needs setup() first


@pytest.mark.skip(reason="requires full database stack")
def test_migrate_sqlite_to_postgres(tmp_path):
    settings.BASE_DIR = tmp_path
    sqlite_path = tmp_path / "db.sqlite3"
    target_path = tmp_path / "target.sqlite3"

    base_config = settings.DATABASES["default"].copy()
    source_config = base_config.copy()
    source_config["NAME"] = str(sqlite_path)
    settings.DATABASES["sqlite_source"] = source_config
    connections.databases["sqlite_source"] = source_config
    for app in ["contenttypes", "auth"]:
        call_command("migrate", app, database="sqlite_source", verbosity=0)
    Group.objects.using("sqlite_source").create(name="editors")

    target_config = base_config.copy()
    target_config["NAME"] = str(target_path)
    settings.DATABASES["default"] = target_config
    connections.databases["default"] = target_config
    for app in ["contenttypes", "auth"]:
        call_command("migrate", app, database="default", verbosity=0)

    # Existing data in auth tables should not break migration
    Group.objects.using("default").create(name="editors")

    call_command("migrate_sqlite_to_postgres", "auth")

    # The pre-existing group is preserved and no duplicate is created
    assert Group.objects.using("default").filter(name="editors").count() == 1
    assert not sqlite_path.exists()
    assert (tmp_path / "db.bak").exists()


@pytest.mark.skip(reason="requires full database stack")
def test_migrate_sqlite_to_postgres_resets_sequences(tmp_path):
    settings.BASE_DIR = tmp_path
    sqlite_path = tmp_path / "db.sqlite3"
    target_path = tmp_path / "target.sqlite3"

    base_config = settings.DATABASES["default"].copy()
    source_config = base_config.copy()
    source_config["NAME"] = str(sqlite_path)
    settings.DATABASES["sqlite_source"] = source_config
    connections.databases["sqlite_source"] = source_config
    for app in ["contenttypes", "auth"]:
        call_command("migrate", app, database="sqlite_source", verbosity=0)
    Group.objects.using("sqlite_source").create(name="editors")

    target_config = base_config.copy()
    target_config["NAME"] = str(target_path)
    settings.DATABASES["default"] = target_config
    connections.databases["default"] = target_config
    for app in ["contenttypes", "auth"]:
        call_command("migrate", app, database="default", verbosity=0)

    try:
        call_command("migrate_sqlite_to_postgres", "auth")
        group = Group.objects.using("default").create(name="admins")
        assert group.id == 2
    finally:
        settings.DATABASES["default"] = base_config
        connections.databases["default"] = base_config

