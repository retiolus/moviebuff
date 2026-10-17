from django.apps import AppConfig


class ListsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "lists"

    def ready(self):
        # A film merged into another takes its place on every list; the movies
        # app cannot know this one exists, so it says so and this listens.
        from . import receivers  # noqa: F401
