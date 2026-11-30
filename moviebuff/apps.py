from django.apps import AppConfig


class MoviebuffConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "moviebuff"

    def ready(self):
        # The catalogue says when it has read a title, without knowing who listens.
        from . import receivers  # noqa: F401
