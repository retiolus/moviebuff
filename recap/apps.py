from django.apps import AppConfig


class RecapConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "recap"

    def ready(self):
        from . import receivers  # noqa: F401
