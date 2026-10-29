import sys
from pathlib import Path

from django.apps import AppConfig
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

# The two commands that bring a PostgreSQL database level with a SQLite one.
PREPARING_COMMANDS = frozenset({"migrate", "migrate_sqlite_to_postgres"})


def refuse_unmigrated_sqlite(*, engine: str, base_dir: Path, argv: list[str]) -> None:
    """Refuse to serve PostgreSQL while the SQLite database it replaces is still there.

    A server switched to PostgreSQL before its rows were copied across would start on
    an empty database and look like every account had vanished. The SQLite file is the
    evidence: ``migrate_sqlite_to_postgres`` renames it once the copy is done, and an
    installation that started on PostgreSQL never had one.
    """
    if not engine.startswith("django.db.backends.postgresql"):
        return
    if PREPARING_COMMANDS.intersection(argv):
        return
    if (base_dir / "db.sqlite3").exists():
        raise ImproperlyConfigured(
            "SQLite database detected. Run `migrate_sqlite_to_postgres`.",
        )


class MoviebuffConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "moviebuff"

    def ready(self) -> None:
        refuse_unmigrated_sqlite(
            engine=settings.DATABASES["default"].get("ENGINE", ""),
            base_dir=Path(settings.BASE_DIR),
            argv=sys.argv,
        )
