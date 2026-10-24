"""What a server must not go live with."""

from collections.abc import Sequence

from django.apps import AppConfig
from django.contrib.auth import get_user_model
from django.core.checks import Error, Tags, register
from django.db import DatabaseError

from .models import FediInstanceActor


@register(Tags.database)
def no_member_named_after_the_server(
    app_configs: Sequence[AppConfig] | None, **kwargs: object
) -> list[Error]:
    """Refuse a database holding an account the server's own actor would stand in for.

    The server's actor answers to the domain's name in WebFinger (see
    :class:`fedi.models.FediInstanceActor`), and sign-up keeps that name from
    anybody new. An account that already has it, or was given it by hand, would
    be found as the server, and peers would take the server for them.
    """
    name = FediInstanceActor.username()
    try:
        taken = bool(name) and get_user_model().objects.filter(username__iexact=name).exists()
    except DatabaseError:
        # Before the first migration there are no accounts to collide with.
        return []
    if not taken:
        return []
    return [
        Error(
            f"An account is named {name!r}, the name the server's own actor answers to.",
            hint="Rename the account before this server serves /actor.",
            id="fedi.E001",
        )
    ]
