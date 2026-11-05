from django.apps import AppConfig


class PeopleConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "people"

    def ready(self):
        # The catalogue reads credits along with everything else about a title, but
        # cannot know this app exists: it says what it read, and this keeps who.
        from . import receivers  # noqa: F401
