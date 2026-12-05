"""What the imports app does when an account goes: no Plex token is left live behind it."""

from django.conf import settings
from django.db import transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from imports import plex
from imports.models import PlexSignIn


@receiver(pre_delete, sender=settings.AUTH_USER_MODEL)
def end_plex_sign_in(sender, instance, **kwargs):
    """Sign out a PIN or token the row still holds, once the deletion is kept: plex.tv is slow."""
    held = (
        PlexSignIn.objects.filter(user=instance)
        .exclude(pin_id="", token="")
        .values_list("pin_id", "token")
        .first()
    )
    if held is not None:
        client = plex.client_id_for(instance)
        transaction.on_commit(lambda: plex.sign_out(client, *held))
