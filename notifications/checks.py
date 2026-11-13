"""What a server should be told about before it sends a single notification."""

from collections.abc import Sequence

from django.apps import AppConfig
from django.conf import settings
from django.core import checks

from connectors import webpush

from .push import push_contact


@checks.register()
def push_contact_is_accepted(
    app_configs: Sequence[AppConfig] | None, **kwargs: object
) -> list[checks.Warning]:
    """Warn about a push contact the library refuses, which it does on every message.

    Said here, where ``migrate`` and ``check`` print it, because the refusal
    itself only reaches the worker's log.
    """
    if not settings.WEBPUSH_ENABLED:
        return []
    given = settings.WEBPUSH_CONTACT
    used = push_contact()
    warnings = []
    if given and given != used:
        warnings.append(
            checks.Warning(
                f"WEBPUSH_CONTACT {given!r} is refused by push services; "
                f"{used!r} is given instead.",
                hint="Use a mailto: address, or an https:// address with no path.",
                id="notifications.W001",
            )
        )
    if not webpush.accepts_contact(used):
        warnings.append(
            checks.Warning(
                f"Push services cannot be given {used!r} as this server's contact.",
                hint="Set WEBPUSH_CONTACT to a mailto: address.",
                id="notifications.W002",
            )
        )
    return warnings
