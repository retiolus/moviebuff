"""What has to follow a write in ``fedi`` without the writer knowing of it."""

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import FediRemoteActor, FediReply, domain_block_of, forget_domain_blocks, kept_servers


def _first_seen(server: str) -> None:
    """Have the servers kept read again when one under a blocked domain is new here.

    Once the row is committed: forgotten before, the list could be read again
    by another process without it, and kept so for as long as it is cached.
    """
    if server and server not in kept_servers() and domain_block_of(server):
        transaction.on_commit(forget_domain_blocks)


@receiver(post_save, sender=FediRemoteActor)
def _account_held(sender, instance, created, **kwargs):
    if created:
        _first_seen(instance.server)


@receiver(post_save, sender=FediReply)
def _answer_held(sender, instance, created, **kwargs):
    if created:
        _first_seen(instance.author_server)
