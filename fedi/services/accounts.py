"""Accounts of other servers kept away one by one, and their posts put out of sight.

What :mod:`fedi.services.domains` does for a whole server, for one account. The
blocks are read from the cache wherever a domain block is
(:func:`fedi.models.account_blocks`); each change here forgets it once the change
is in the database. Nothing here is sent to the account's server.
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import QuerySet, Value
from django.db.models.functions import Concat
from django.utils import timezone

from fedi.models import (
    FediAccountBlock,
    FediFollower,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteList,
    FediRemoteState,
    FediRemovedPost,
    FediReply,
    forget_account_blocks,
)
from fedi.services.remote_lists import owing_titles, schedule_reads
from fedi.utils import actor_spellings
from moviebuff.logs import log_evt

SUSPEND = FediAccountBlock.Severity.SUSPEND
LIMIT = FediAccountBlock.Severity.LIMIT


def bare(actor_id: str) -> str:
    """An account's address as a block keeps it: without its trailing slash."""
    return (actor_id or "").rstrip("/")


@transaction.atomic
def block_account(
    *, actor_id: str, severity: str, reason: str = "", handle: str = ""
) -> FediAccountBlock:
    """Suspend or limit the account at ``actor_id``, or change how it is kept.

    Suspending cuts its follows across, both ways, without a word to its server,
    as a domain's suspension does.
    """
    address = bare(actor_id)
    was = (
        FediAccountBlock.objects.select_for_update()
        .filter(actor_id=address)
        .values_list("severity", flat=True)
        .first()
    )
    defaults = {"severity": severity, "reason": reason}
    if handle:
        defaults["handle"] = handle
    block, _ = FediAccountBlock.objects.update_or_create(actor_id=address, defaults=defaults)
    cut = 0
    if severity == SUSPEND:
        spellings = actor_spellings(address)
        cut += FediFollower.objects.filter(remote_actor_id__in=spellings).delete()[0]
        cut += FediFollowing.objects.filter(remote_actor_id__in=spellings).delete()[0]
    elif was == SUSPEND:
        _read_its_lists_again(address)
    transaction.on_commit(forget_account_blocks)
    log_evt("account.blocked", severity=severity, follows_cut=cut)
    return block


def _read_its_lists_again(address: str) -> None:
    # A read made while the account was suspended set nothing to come back.
    lists = FediRemoteList.objects.filter(remote_actor__id__in=actor_spellings(address))
    schedule_reads(owing_titles(lists))


@transaction.atomic
def unblock_account(actor_id: str) -> bool:
    """Deal with the account again. The follows a suspension cut stay cut."""
    address = bare(actor_id)
    was = FediAccountBlock.objects.filter(actor_id=address).values_list("severity", flat=True)
    was = was.first()
    removed, _ = FediAccountBlock.objects.filter(actor_id=address).delete()
    transaction.on_commit(forget_account_blocks)
    if removed and was == SUSPEND:
        _read_its_lists_again(address)
    if removed:
        log_evt("account.unblocked")
    return bool(removed)


def purge_account(actor_id: str) -> bool:
    """Forget what a suspended account left here, the way a purged domain's accounts go.

    The account with its posts, reviews and lists; its answers tombstoned and
    emptied, so that our members' answers under them stay; the posts of it a
    moderator removed, with the marks. Kept: its block, reports and the copies
    they hold, and what our members decided about it. ``False`` unless it is
    suspended.
    """
    from fedi.services.profiles import forget_remote_actor, forget_the_person_behind

    address = bare(actor_id)
    if not FediAccountBlock.objects.filter(actor_id=address, severity=SUSPEND).exists():
        log_evt("account.purge.skipped")
        return False
    spellings = actor_spellings(address)
    # Read before the rows that name them go: the refresher would ask for them again.
    notes = set(
        FediReply.objects.filter(author_actor_id__in=spellings).values_list("ap_id", flat=True)
    )
    notes |= set(
        FediRemoteActivity.objects.filter(remote_actor_id__in=spellings).values_list(
            "object_id", flat=True
        )
    )
    notes |= set(
        FediRemoteList.objects.filter(remote_actor_id__in=spellings).values_list(
            "note_id", flat=True
        )
    )
    for spelling in spellings:
        forget_remote_actor(spelling)
        forget_the_person_behind(spelling)
    FediRemoteState.objects.filter(ap_id__in=spellings | notes).delete()
    FediRemovedPost.objects.filter(author_id__in=actor_spellings(address)).delete()
    FediAccountBlock.objects.filter(actor_id=address).update(purged_at=timezone.now())
    log_evt("account.purged")
    return True


def remove_post(*, note_id: str, author_id: str) -> bool:
    """Put one post or answer out of sight for everybody here. ``False`` if it already was."""
    _, made = FediRemovedPost.objects.get_or_create(
        note_id=note_id, defaults={"author_id": bare(author_id)}
    )
    if made:
        log_evt("post.removed")
    return made


def restore_post(note_id: str) -> bool:
    """Show a removed post again. Returns whether it was removed."""
    gone, _ = FediRemovedPost.objects.filter(note_id=note_id).delete()
    if gone:
        log_evt("post.restored")
    return bool(gone)


def removed_notes():
    """The ids of the posts and answers removed, as a subquery for ``__in``."""
    return FediRemovedPost.objects.values("note_id")


def without_removed(qs: QuerySet, field: str = "object_id", *, as_minted: bool = False):
    """Narrow ``qs`` to the rows whose ``field`` names no post or answer a moderator removed.

    ``as_minted`` for a column keeping the address as its server wrote it, which
    may end in the slash NeoDB puts there; every other one is spelled as
    :attr:`FediRemovedPost.note_id` is.
    """
    qs = qs.exclude(**{f"{field}__in": removed_notes()})
    if as_minted:
        slashed = FediRemovedPost.objects.annotate(slashed=Concat("note_id", Value("/")))
        qs = qs.exclude(**{f"{field}__in": slashed.values("slashed")})
    return qs


def is_removed(note_id: str) -> bool:
    return bool(note_id) and FediRemovedPost.objects.filter(note_id=note_id).exists()
