"""Servers kept away: a domain suspended, or limited, by this server's moderators.

The list is read from the cache on every feed, delivery and fetch
(:func:`fedi.models.domain_blocks`); each change here forgets it once the change
is in the database, so no reader is handed a list from before it.
"""

from __future__ import annotations

from django.db import transaction

from fedi.models import (
    FediActor,
    FediDomainBlock,
    FediFollower,
    FediFollowing,
    FediRemoteList,
    addressed_on,
    domain_block_of,
    forget_domain_blocks,
    nearest_block,
    server_of,
)
from fedi.services.remote_lists import owing_titles, schedule_reads
from moviebuff.logs import log_evt

SUSPEND = FediDomainBlock.Severity.SUSPEND
LIMIT = FediDomainBlock.Severity.LIMIT


def kept_away(address: str) -> str | None:
    """Return how far the server holding ``address`` is kept, or ``None``."""
    return domain_block_of(server_of(address))


def is_suspended(address: str) -> bool:
    return kept_away(address) == SUSPEND


def unheard_by(actor: FediActor | None, address: str) -> bool:
    """Whether ``actor`` is not to hear from that account for its server's sake.

    Never from a suspended one; from a limited one, only if they follow it.
    """
    severity = kept_away(address)
    if severity == SUSPEND:
        return True
    if severity == LIMIT:
        return (
            actor is None
            or not actor.following.filter(
                remote_actor_id=address, state=FediFollowing.ACCEPTED
            ).exists()
        )
    return False


@transaction.atomic
def block_domain(*, domain: str, severity: str, reason: str = "") -> FediDomainBlock:
    """Suspend or limit ``domain`` and the domains under it.

    Suspending cuts every follow across, both ways, without a word to the other
    side: nothing would be delivered to it anyway, and nothing it sends is read.
    """
    # By the block that kept it, its own or a parent's, and by the table: the cached
    # blocks are forgotten only once a change is committed.
    was = nearest_block(domain, dict(FediDomainBlock.objects.values_list("domain", "severity")))
    block, _ = FediDomainBlock.objects.update_or_create(
        domain=domain, defaults={"severity": severity, "reason": reason}
    )
    cut = 0
    if severity == SUSPEND:
        cut += FediFollower.objects.filter(addressed_on([domain], "remote_actor_id")).delete()[0]
        cut += FediFollowing.objects.filter(addressed_on([domain], "remote_actor_id")).delete()[0]
    elif was == SUSPEND:
        # A suspension eased to a limit: a read made while suspended set nothing
        # to come back.
        lists = FediRemoteList.objects.filter(addressed_on([domain], "remote_actor__id"))
        schedule_reads(owing_titles(lists))
    transaction.on_commit(forget_domain_blocks)
    log_evt("domain.blocked", domain=domain, severity=severity, follows_cut=cut)
    return block


@transaction.atomic
def unblock_domain(domain: str) -> bool:
    """Deal with ``domain`` again. The follows a suspension cut stay cut."""
    was = FediDomainBlock.objects.filter(domain=domain).values_list("severity", flat=True).first()
    removed, _ = FediDomainBlock.objects.filter(domain=domain).delete()
    transaction.on_commit(forget_domain_blocks)
    if removed:
        if was == SUSPEND:
            # A read made while the server was suspended set nothing to come back.
            lists = FediRemoteList.objects.filter(addressed_on([domain], "remote_actor__id"))
            schedule_reads(owing_titles(lists))
        log_evt("domain.unblocked", domain=domain)
    return bool(removed)
