from __future__ import annotations

from collections import Counter
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core.management import BaseCommand, CommandError, call_command
from django.core.management.color import no_style
from django.db import connections, transaction
from django.db.utils import OperationalError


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
        except OperationalError as exc:
            raise CommandError(
                "Impossible de se connecter à PostgreSQL — vérifier utilisateur/mot de passe"
            ) from exc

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
            "CONN_HEALTH_CHECKS": False,
            "ATOMIC_REQUESTS": False,
            "AUTOCOMMIT": True,
            "OPTIONS": {},
        }
        connections.databases["sqlite_source"] = settings.DATABASES["sqlite_source"]

        try:
            call_command("migrate", database="sqlite_source")
        except OperationalError as exc:
            raise CommandError(
                "Failed to apply migrations on SQLite source database. "
                "Run 'python manage.py migrate --database sqlite_source' manually."
            ) from exc

        selected = set(app_labels) if app_labels else None
        chunk_size = 1000
        counts: Counter[str] = Counter()
        migrated_models = set()
        with transaction.atomic(using="default"):
            for app_config in apps.get_app_configs():
                if selected and app_config.label not in selected:
                    continue
                for model in app_config.get_models():
                    try:
                        queryset = model.objects.using("sqlite_source").all()
                    except Exception:
                        continue

                    total = queryset.count()
                    if not total:
                        continue

                    migrated_models.add(model)
                    migrated = 0
                    self.stdout.write(f"{model.__name__}: 0/{total}")
                    batch = []
                    for obj in queryset.iterator(chunk_size=chunk_size):
                        obj._state.adding = True
                        obj._state.db = "default"
                        batch.append(obj)
                        if len(batch) >= chunk_size:
                            model.objects.using("default").bulk_create(
                                batch, batch_size=chunk_size, ignore_conflicts=True
                            )
                            migrated += len(batch)
                            counts[model.__name__] += len(batch)
                            self.stdout.write(
                                f"{model.__name__}: {migrated}/{total}"
                            )
                            batch = []
                    if batch:
                        model.objects.using("default").bulk_create(
                            batch, batch_size=chunk_size, ignore_conflicts=True
                        )
                        migrated += len(batch)
                        counts[model.__name__] += len(batch)
                        self.stdout.write(f"{model.__name__}: {migrated}/{total}")

        if migrated_models:
            connection = connections["default"]
            with connection.cursor() as cursor:
                for sql in connection.ops.sequence_reset_sql(no_style(), migrated_models):
                    cursor.execute(sql)

        if counts:
            self.stdout.write("\nRésumé de la migration :")
            self.stdout.write("Modèle\tObjets migrés")
            for model_name, migrated in counts.items():
                self.stdout.write(f"{model_name}\t{migrated}")
        else:
            self.stdout.write(self.style.WARNING("Aucun objet migré."))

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
