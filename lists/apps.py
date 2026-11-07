from django.apps import AppConfig


class ListsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "lists"

    def ready(self):
        # A film merged into another takes its place on every list, and a film or
        # a series leaving the catalogue changes every list it was on; the
        # catalogue cannot know this app exists, so it says so and this listens.
        from . import receivers  # noqa: F401
