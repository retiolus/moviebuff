from django.apps import AppConfig


class ListsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "lists"

    def ready(self):
        # A film merged into another, or leaving the catalogue, changes every list it was on; the
        # catalogue cannot know this app, so this listens.
        from . import receivers  # noqa: F401
