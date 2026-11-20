"""What the staff does about held mentions and the filter that holds them, each step logged."""

from dataclasses import dataclass

from django.core.exceptions import PermissionDenied
from django.db import transaction

from fedi.models import FediAccountBlock, FediSpamSettings
from fedi.services.spam import reject_held, release_held
from notifications.services import alert_handled

from ..access import can
from ..models import Capability, ModerationAction
from ..selectors_spam import held_groups, held_notes_from
from .alerts import held_key
from .log import record
from .remote_accounts import account_block

RELEASE = "release"
REJECT = "reject"
SUSPEND = "suspend"
SETTINGS_FIELDS = ("enabled", "min_mentions", "new_account_hours", "keywords", "kept_days")


@dataclass
class Outcome:
    """What one decision did: notes decided, deliveries in them, and accounts suspended."""

    notes: int = 0
    rows: int = 0
    suspended: int = 0
    already: int = 0


def _may(by, capability: str) -> None:
    if not can(by, capability):
        raise PermissionDenied


def _decide(*, by, group: dict, kind: str, act) -> int:
    """Apply ``act`` to each delivery of the note and log it once. Returns how many it changed."""
    with transaction.atomic():
        changed = sum(1 for rec in group["rows"] if act(rec))
        if changed:
            sender = group["sender"]
            record(
                by=by,
                kind=kind,
                target_label=sender["handle"],
                target_ref=f"account:{sender['address']}" if sender["address"] else "",
                data={"rows": changed, "reasons": group["codes"]},
            )
            for sender, note in {
                (rec.held_sender, rec.held_note_id or f"#{rec.pk}") for rec in group["rows"]
            }:
                alert_handled(held_key(sender, note), by=by)
    return changed


def held_decide(*, by, notes: list[str], action: str) -> Outcome:
    """Release or reject the held notes, or reject them and suspend whoever sent them.

    Suspending takes every other note of those senders still held with it: they
    are the same wave, and nothing a suspended account sent is worth reading.
    """
    _may(by, Capability.MANAGE_REPORTS)
    if action == SUSPEND:
        _may(by, Capability.MANAGE_FEDERATION)
    groups = held_groups(notes)
    if action == SUSPEND:
        senders = {address for group in groups for address in group["senders"]}
        groups = held_groups([*notes, *held_notes_from(senders)])
    kind, act = (
        (ModerationAction.Kind.MENTION_RELEASED, release_held)
        if action == RELEASE
        else (ModerationAction.Kind.MENTION_REJECTED, reject_held)
    )
    outcome = Outcome()
    for group in groups:
        changed = _decide(by=by, group=group, kind=kind, act=act)
        if changed:
            outcome.notes += 1
            outcome.rows += changed
        else:
            outcome.already += 1
    if action == SUSPEND:
        for address in sorted({address for group in groups for address in group["senders"]}):
            outcome.suspended += account_block(
                by=by,
                actor_id=address,
                severity=FediAccountBlock.Severity.SUSPEND,
                reason=None,
            )
    return outcome


@transaction.atomic
def spam_settings_change(
    *,
    by,
    enabled: bool,
    min_mentions: int,
    new_account_hours: int,
    keywords: str,
    kept_days: int,
) -> list[str]:
    """Save how mentions are screened. Returns the names of the settings that changed.

    The log keeps which settings changed and how many words the list holds,
    never the words: they are what a spammer would want to read.
    """
    _may(by, Capability.MANAGE_SETTINGS)
    row = FediSpamSettings.objects.select_for_update().filter(pk=1).first() or FediSpamSettings(
        pk=1
    )
    new = {
        "enabled": enabled,
        "min_mentions": min_mentions,
        "new_account_hours": new_account_hours,
        "keywords": keywords,
        "kept_days": kept_days,
    }
    changed = [name for name in SETTINGS_FIELDS if getattr(row, name) != new[name]]
    if not changed:
        return []
    for name in changed:
        setattr(row, name, new[name])
    row.full_clean()
    row.save()
    data = {"fields": changed}
    if "keywords" in changed:
        data["keyword_lines"] = len(keywords.splitlines())
    record(
        by=by,
        kind=ModerationAction.Kind.SPAM_SETTINGS_CHANGED,
        target_label="",
        data=data,
    )
    return changed
