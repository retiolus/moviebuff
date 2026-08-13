from django.apps import AppConfig


class TvConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "tv"

    def ready(self):
        # Connect the federation receivers, the way MoviesConfig.ready() does.
        from . import signals  # noqa: F401
