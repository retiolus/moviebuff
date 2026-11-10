"""What the staff does about other servers, each step logged: blocks, purges, deliveries, notes."""

from django.core.exceptions import PermissionDenied
from django.db import transaction

from fedi.models import FediDomainBlock, FediServer
from fedi.services.domains import block_domain, unblock_domain
from fedi.services.servers import restart_delivery, stop_delivery

from ..access import can
from ..models import Capability, ModerationAction, ServerNote
from .log import record

SUSPEND = FediDomainBlock.Severity.SUSPEND
# What a block carries, beyond its domain.
BLOCK_FIELDS = ("severity", "reason", "public_comment", "obfuscate", "reject_reports")


class PurgeRefused(Exception):
    """A purge asked of a domain or account that is not suspended: only a suspension earns one."""


def _may_handle(by) -> None:
    if not can(by, Capability.MANAGE_FEDERATION):
        raise PermissionDenied


@transaction.atomic
def domain_block_save(*, by, domain: str, **fields) -> FediDomainBlock:
    """Block ``domain``, or change how it is blocked. Logs what changed."""
    _may_handle(by)
    before = FediDomainBlock.objects.select_for_update().filter(domain=domain).first()
    was = {name: getattr(before, name) for name in BLOCK_FIELDS} if before else None
    block = block_domain(domain=domain, **{name: fields[name] for name in BLOCK_FIELDS})
    now = {name: getattr(block, name) for name in BLOCK_FIELDS}
    if was is None:
        record(
            by=by,
            kind=ModerationAction.Kind.DOMAIN_BLOCKED,
            target_label=domain,
            target_ref=f"domain:{domain}",
            data={"severity": block.severity, "reject_reports": block.reject_reports},
        )
    elif was != now:
        record(
            by=by,
            kind=ModerationAction.Kind.DOMAIN_CHANGED,
            target_label=domain,
            target_ref=f"domain:{domain}",
            data={name: [was[name], now[name]] for name in BLOCK_FIELDS if was[name] != now[name]},
        )
    return block


@transaction.atomic
def domain_unblock(*, by, domain: str) -> bool:
    """Deal with ``domain`` again. Returns whether it was blocked."""
    _may_handle(by)
    lifted = unblock_domain(domain)
    if lifted:
        record(
            by=by,
            kind=ModerationAction.Kind.DOMAIN_UNBLOCKED,
            target_label=domain,
            target_ref=f"domain:{domain}",
        )
    return lifted


@transaction.atomic
def domain_purge(*, by, domain: str) -> None:
    """Have a suspended domain's accounts and what they sent forgotten, out of band."""
    from fedi.tasks import purge_suspended_domain

    _may_handle(by)
    if not FediDomainBlock.objects.filter(domain=domain, severity=SUSPEND).exists():
        raise PurgeRefused(domain)
    record(
        by=by,
        kind=ModerationAction.Kind.DOMAIN_PURGED,
        target_label=domain,
        target_ref=f"domain:{domain}",
    )
    transaction.on_commit(lambda: purge_suspended_domain.delay(domain))


@transaction.atomic
def delivery_stop(*, by, host: str) -> bool:
    """Stop deliveries to ``host`` until a moderator restarts them."""
    _may_handle(by)
    stopped = stop_delivery(host)
    if stopped:
        record(
            by=by,
            kind=ModerationAction.Kind.DELIVERY_STOPPED,
            target_label=host,
            target_ref=f"server:{host}",
        )
    return stopped


@transaction.atomic
def delivery_restart(*, by, host: str) -> bool:
    """Deliver to ``host`` again, whoever or whatever stopped it."""
    _may_handle(by)
    restarted = restart_delivery(host)
    if restarted:
        record(
            by=by,
            kind=ModerationAction.Kind.DELIVERY_RESTARTED,
            target_label=host,
            target_ref=f"server:{host}",
        )
    return restarted


def server_note_add(*, by, host: str, text: str) -> ServerNote:
    """Write a note on ``host`` for the other moderators."""
    _may_handle(by)
    note = ServerNote(
        server=FediServer.objects.get_or_create(host=host)[0],
        by=by,
        by_label=by.get_username(),
        text=text.strip(),
    )
    note.full_clean()
    note.save()
    return note
