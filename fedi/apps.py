from django.apps import AppConfig


class FediConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "fedi"

    def ready(self):
        # The checks register themselves; the receivers have a server seen for
        # the first time under a blocked domain join the names pages are
        # narrowed by (see fedi.models.kept_servers).
        from . import checks, receivers  # noqa: F401
