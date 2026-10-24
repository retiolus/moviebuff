from django.apps import AppConfig


class FediConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "fedi"

    def ready(self):
        from . import checks  # noqa: F401 — registers them
