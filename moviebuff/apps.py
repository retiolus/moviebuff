from pathlib import Path
import sys

from django.apps import AppConfig
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


class MoviebuffConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'moviebuff'

    def ready(self) -> None:  # pragma: no cover - tested via integration
        engine = settings.DATABASES["default"].get("ENGINE", "")
        if engine.startswith("django.db.backends.postgresql"):
            if "migrate_sqlite_to_postgres" in sys.argv:
                return
            sqlite_path = Path(settings.BASE_DIR) / "db.sqlite3"
            sentinel = sqlite_path.with_suffix(".bak")
            if sqlite_path.exists() or not sentinel.exists():
                raise ImproperlyConfigured(
                    "SQLite database detected. Run `migrate_sqlite_to_postgres`.",
                )

