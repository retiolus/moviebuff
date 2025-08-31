from __future__ import annotations

from pathlib import Path

from django.conf import settings
from django.core import serializers
from django.core.management import BaseCommand, CommandError, call_command
from django.db import connections, transaction, utils
from django.db.utils import OperationalError
from django.apps import apps


class Command(BaseCommand):
    """Migrate data from a local SQLite database to the configured PostgreSQL database."""

    help = "Migrate data from SQLite to PostgreSQL"

    def add_arguments(self, parser):
        parser.add_argument(
            "app_labels",
            nargs="*",
            help="Restrict dumped data to the specified app labels",
        )

    def handle(self, *app_labels, **options):
        try:
            connections["default"].ensure_connection()
        except OperationalError:
            raise CommandError(
                "Impossible de se connecter à PostgreSQL — vérifier utilisateur/mot de passe"
            )

        table_names = connections["default"].introspection.table_names()
        if "django_migrations" not in table_names:
            msg = (
                "La base PostgreSQL doit être migrée avant l'import — "
                "exécuter 'python manage.py migrate' sur PostgreSQL."
            )
            try:
                proceed = input(
                    "La table 'django_migrations' est absente. Exécuter les migrations maintenant ? [y/N] "
                )
            except EOFError:
                proceed = "n"
            if proceed.lower().startswith("y"):
                call_command("migrate")
                table_names = connections["default"].introspection.table_names()
                if "django_migrations" not in table_names:
                    raise CommandError(msg)
            else:
                raise CommandError(msg)

        sqlite_path = Path(settings.BASE_DIR) / "db.sqlite3"
        if not sqlite_path.exists():
            raise CommandError(f"SQLite database not found at {sqlite_path}")

        postgres_conf = settings.DATABASES["default"]
        postgres_url = self._format_db_url(postgres_conf)
        self.stdout.write(f"Migrating {sqlite_path} to {postgres_url}")

        settings.DATABASES["sqlite_source"] = {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": str(sqlite_path),
            "TIME_ZONE": settings.TIME_ZONE,
            "CONN_MAX_AGE": 0,
            "ATOMIC_REQUESTS": False,
            "AUTOCOMMIT": True,
            "OPTIONS": {},
        }
        connections.databases["sqlite_source"] = settings.DATABASES["sqlite_source"]

        objects = []
        selected = set(app_labels) if app_labels else None
        for app_config in apps.get_app_configs():
            if selected and app_config.label not in selected:
                continue
            for model in app_config.get_models():
                try:
                    objects.extend(model.objects.using("sqlite_source").all())
                except Exception:
                    continue
        data = serializers.serialize("json", objects)
        with transaction.atomic(using="default"):
            for obj in serializers.deserialize("json", data):
                obj.save(using="default")

        backup = sqlite_path.with_suffix(".bak")
        sqlite_path.rename(backup)
        self.stdout.write(self.style.SUCCESS(f"Migration complete. Backup at {backup}"))

    def _format_db_url(self, conf: dict) -> str:
        user = conf.get("USER") or ""
        password = conf.get("PASSWORD") or ""
        auth = f"{user}:{password}@" if user or password else ""
        host = conf.get("HOST") or ""
        port = conf.get("PORT") or ""
        host_part = f"{host}:{port}" if host and port else host
        name = conf.get("NAME") or ""
        return f"postgresql://{auth}{host_part}/{name}"
