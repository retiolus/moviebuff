from django.apps import AppConfig


class FediConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "fedi"

    def ready(self):
        # The checks register themselves; the receivers connect a new server under a
        # blocked domain to the kept-servers list (``fedi.models.kept_servers``).
        from . import checks, receivers  # noqa: F401
