"""What has to follow a write in ``fedi`` without the writer knowing of it."""

from django.db import transaction
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver

from movies.models import Movie
from tv.models import TvShow

from .models import (
    FediRemoteActor,
    FediRemoteList,
    FediReply,
    domain_block_of,
    forget_domain_blocks,
    kept_servers,
)
from .services.remote_lists import schedule_reads
from .services.servers import noticed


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
        noticed(instance.server)


@receiver(post_save, sender=FediReply)
def _answer_held(sender, instance, created, **kwargs):
    if created:
        _first_seen(instance.author_server)


# A peer's title that named the work is pending again once it is gone, and
# nothing else would have its list read: the list itself did not change.
@receiver(pre_delete, sender=Movie)
def _film_leaves_peers_lists(sender, instance, **kwargs):
    schedule_reads(FediRemoteList.objects.filter(items__movie=instance))


@receiver(pre_delete, sender=TvShow)
def _series_leaves_peers_lists(sender, instance, **kwargs):
    schedule_reads(FediRemoteList.objects.filter(items__show=instance))
