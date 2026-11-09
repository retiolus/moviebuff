"""Servers kept away: a domain suspended, or limited, by this server's moderators.

The list is read from the cache on every feed, delivery and fetch
(:func:`fedi.models.domain_blocks`); each change here forgets it once the change
is in the database, so no reader is handed a list from before it.
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from fedi.audience import Visibility, narrower
from fedi.models import (
    FediActor,
    FediDomainBlock,
    FediFollower,
    FediFollowing,
    FediLike,
    FediRemoteActor,
    FediRemoteList,
    FediRemoteState,
    FediReply,
    FediServer,
    FediShare,
    account_block_of,
    addressed_on,
    domain_block_of,
    domains_kept_away,
    forget_domain_blocks,
    nearest_block,
    server_of,
)
from fedi.services.remote_lists import owing_titles, schedule_reads
from moviebuff.logs import log_evt

SUSPEND = FediDomainBlock.Severity.SUSPEND
LIMIT = FediDomainBlock.Severity.LIMIT


def kept_away(address: str) -> str | None:
    """Return how far ``address`` is kept, by its server's block or its own, or ``None``.

    The further of the two: an account suspended on a limited server is suspended.
    """
    kept = {domain_block_of(server_of(address)), account_block_of(address)}
    if SUSPEND in kept:
        return SUSPEND
    return LIMIT if LIMIT in kept else None


def is_suspended(address: str) -> bool:
    return kept_away(address) == SUSPEND


def published_as(actor: FediActor | None, visibility: str) -> str:
    """Return the visibility a new post of ``actor``'s goes out with.

    A member the moderators limited is kept off the timelines of whoever does
    not follow them, on other servers as here: what they write for everyone is
    sent unlisted, as Mastodon sends a limited account's. Their entries keep
    what they chose, so nothing is left to put back when the limit is lifted.
    """
    if actor is None or account_block_of(actor.actor_id) != LIMIT:
        return visibility
    return narrower(visibility, Visibility.UNLISTED)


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
def block_domain(
    *,
    domain: str,
    severity: str,
    reason: str = "",
    public_comment: str = "",
    obfuscate: bool = False,
    reject_reports: bool = False,
) -> FediDomainBlock:
    """Suspend, limit or refuse the reports of ``domain`` and the domains under it.

    Suspending cuts every follow across, both ways, without a word to the other
    side: nothing would be delivered to it anyway, and nothing it sends is read.
    """
    # By the block that kept it, its own or a parent's, and by the table: the cached
    # blocks are forgotten only once a change is committed.
    was = nearest_block(domain, domains_kept_away())
    block, _ = FediDomainBlock.objects.update_or_create(
        domain=domain,
        defaults={
            "severity": severity,
            "reason": reason,
            "public_comment": public_comment,
            "obfuscate": obfuscate,
            "reject_reports": reject_reports,
        },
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


# Accounts forgotten per pass: each one is a handful of queries, and a large
# server has thousands.
PURGE_BATCH = 200


def _under(domain: str, field: str) -> Q:
    return Q(**{field: domain}) | Q(**{f"{field}__endswith": f".{domain}"})


def purgeable_hosts(domain: str) -> list[str]:
    """The servers under ``domain`` its suspension applies to: none a narrower block lets off.

    A block on a subdomain is the nearest one for it, so a server limited under
    a suspended domain is limited, and is not purged with it.
    """
    names = {domain}
    for model, field in (
        (FediRemoteActor, "server"),
        (FediReply, "author_server"),
        (FediRemoteState, "host"),
        (FediServer, "host"),
    ):
        names |= set(
            model.objects.filter(_under(domain, field))
            .order_by()
            .values_list(field, flat=True)
            .distinct()
        )
    return sorted(name for name in names if domain_block_of(name) == SUSPEND)


def purge_domain(domain: str) -> dict:
    """Forget what a suspended domain left here: its accounts and everything they sent.

    Each account goes the way one whose own server deleted it goes
    (:func:`fedi.services.profiles.forget_remote_actor`): the account with its
    posts, reviews and lists, and its answers tombstoned rather than deleted, so
    that our members' answers under them stay. Kept: reports and the copies
    they hold, and what our members decided about those accounts — blocks,
    mutes, reactions. Only while the suspension stands, and only for the servers
    under it no narrower block lets off (:func:`purgeable_hosts`).
    """
    from fedi.services.profiles import forget_remote_actor, forget_the_person_behind
    from notifications.models import Notification

    if not FediDomainBlock.objects.filter(domain=domain, severity=SUSPEND).exists():
        log_evt("domain.purge.skipped", domain=domain)
        return {}
    hosts = purgeable_hosts(domain)
    accounts = 0
    while ids := list(
        FediRemoteActor.objects.filter(server__in=hosts).values_list("id", flat=True)[:PURGE_BATCH]
    ):
        for actor_id in ids:
            forget_remote_actor(actor_id)
            accounts += 1
    # What accounts this server never kept a row for left: answers, reactions
    # and the notifications they raised.
    strays = set(
        FediReply.objects.filter(author_server__in=hosts, deleted_at__isnull=True)
        .values_list("author_actor_id", flat=True)
        .distinct()
    )
    for model in (FediLike, FediShare, Notification):
        strays |= set(
            model.objects.filter(addressed_on(hosts, "actor_id"))
            .order_by()
            .values_list("actor_id", flat=True)
            .distinct()
        )
    for actor_id in strays:
        forget_the_person_behind(actor_id)
    # Kept by the name as it was read, which is not always spelled as above.
    states = FediRemoteState.objects.filter(
        Q(host__in=hosts) | addressed_on(hosts, "ap_id")
    ).delete()[0]
    FediServer.objects.filter(host__in=hosts).update(purged_at=timezone.now())
    purged = {"accounts": accounts, "strays": len(strays), "states": states}
    log_evt("domain.purged", domain=domain, hosts=len(hosts), **purged)
    return purged
