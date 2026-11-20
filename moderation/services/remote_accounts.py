"""What the staff does about accounts of other servers, each step logged."""

from django.core.exceptions import PermissionDenied
from django.db import transaction

from fedi.models import FediAccountBlock, FediRemovedPost, FediReport
from fedi.services.accounts import (
    bare,
    block_account,
    remove_post,
    restore_post,
    unblock_account,
)

from ..access import can
from ..models import AccountNote, Capability, ModerationAction
from ..selectors_accounts import account_handle, account_of, held_notes
from .log import record
from .servers import PurgeRefused

SUSPEND = FediAccountBlock.Severity.SUSPEND
KIND_OF_SEVERITY = {
    FediAccountBlock.Severity.LIMIT: ModerationAction.Kind.ACCOUNT_LIMITED,
    FediAccountBlock.Severity.SUSPEND: ModerationAction.Kind.ACCOUNT_SUSPENDED,
}


def _may_handle(by) -> None:
    if not can(by, Capability.MANAGE_FEDERATION):
        raise PermissionDenied


def _ref(address: str) -> str:
    return f"account:{bare(address)}"


def _with_report(data: dict, report) -> dict:
    return {**data, "report": report.pk} if report is not None else data


@transaction.atomic
def account_block(
    *,
    by,
    actor_id: str,
    severity: str,
    reason: str | None = "",
    report: FediReport | None = None,
) -> bool:
    """Limit or suspend the account, or change how it is kept. Returns whether anything changed.

    ``reason`` ``None`` keeps the note the block already carries.
    """
    _may_handle(by)
    account = account_of(actor_id)
    was = FediAccountBlock.objects.select_for_update().filter(actor_id=account.address).first()
    if reason is None:
        reason = was.reason if was is not None else ""
    reason = reason.strip()
    if was is not None and (was.severity, was.reason) == (severity, reason):
        return False
    handle = account_handle(account)
    block_account(actor_id=account.address, severity=severity, reason=reason, handle=handle)
    data = {
        "severity": [was.severity, severity] if was is not None else severity,
        "reason_changed": was.reason != reason if was is not None else bool(reason),
    }
    record(
        by=by,
        kind=KIND_OF_SEVERITY[severity],
        target_label=handle,
        target_ref=_ref(account.address),
        data=_with_report(data, report),
    )
    return True


@transaction.atomic
def account_unblock(*, by, actor_id: str) -> bool:
    """Deal with the account again. Returns whether it was kept away."""
    _may_handle(by)
    account = account_of(actor_id)
    handle = account_handle(account)
    lifted = unblock_account(account.address)
    if lifted:
        record(
            by=by,
            kind=ModerationAction.Kind.ACCOUNT_UNBLOCKED,
            target_label=handle,
            target_ref=_ref(account.address),
        )
    return lifted


@transaction.atomic
def account_purge(*, by, actor_id: str) -> None:
    """Have a suspended account and what it left forgotten, out of band."""
    from ..tasks import purge_remote_account

    _may_handle(by)
    account = account_of(actor_id)
    if account.block is None or account.block.severity != SUSPEND:
        raise PurgeRefused(account.address)
    record(
        by=by,
        kind=ModerationAction.Kind.ACCOUNT_PURGED,
        target_label=account_handle(account),
        target_ref=_ref(account.address),
    )
    transaction.on_commit(lambda: purge_remote_account.delay(account.address))


def _post_removed(*, by, account, note_id: str, report, note: str = "") -> bool:
    if not remove_post(note_id=note_id, author_id=account.address):
        return False
    data = {"account": account.address}
    if note.strip():
        data["note"] = note.strip()
    record(
        by=by,
        kind=ModerationAction.Kind.POST_REMOVED,
        target_label=account_handle(account),
        target_ref=f"post:{note_id}",
        data=_with_report(data, report),
    )
    return True


@transaction.atomic
def post_remove(*, by, actor_id: str, note_id: str, note: str = "") -> bool | None:
    """Put one post or answer of the account out of sight, ``note`` kept in the log.

    ``None`` when this server holds no such post of the account, ``False`` when
    it was already out of sight.
    """
    _may_handle(by)
    account = account_of(actor_id)
    if not held_notes(account.address, [note_id]):
        return None
    return _post_removed(by=by, account=account, note_id=note_id, report=None, note=note)


@transaction.atomic
def post_restore(*, by, actor_id: str, note_id: str) -> bool:
    """Show a removed post of the account again. Returns whether it was removed."""
    _may_handle(by)
    account = account_of(actor_id)
    removed = FediRemovedPost.objects.filter(note_id=note_id, author_id=account.address).exists()
    if not removed or not restore_post(note_id):
        return False
    record(
        by=by,
        kind=ModerationAction.Kind.POST_RESTORED,
        target_label=account_handle(account),
        target_ref=f"post:{note_id}",
        data={"account": account.address},
    )
    return True


@transaction.atomic
def report_posts_remove(*, by, report: FediReport) -> int:
    """Put out of sight every post a report names that is held here. Returns how many went."""
    _may_handle(by)
    account = account_of(report.account)
    gone = 0
    for note_id in held_notes(account.address, report.posts):
        gone += _post_removed(by=by, account=account, note_id=note_id, report=report)
    return gone


def account_note_add(*, by, actor_id: str, text: str) -> AccountNote:
    """Write a note on the account for the other moderators."""
    _may_handle(by)
    note = AccountNote(
        actor_id=bare(actor_id),
        by=by,
        by_label=by.get_username(),
        text=text.strip(),
    )
    note.full_clean()
    note.save()
    return note
