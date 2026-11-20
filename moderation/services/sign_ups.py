"""What the staff does about who joins, each step logged: answers, invitations, blocks, settings."""

from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.db import transaction

from notifications.services import alert_handled
from users.models import Invite, SignUpRequest
from users.services import NameTaken, accept, drop, refuse, tell_accepted
from users.services_gate import (
    email_domain_block,
    email_domain_unblock,
    invite_create,
    invite_revoke,
    sign_up_settings_save,
)

from ..access import can, forget_standing
from ..models import Capability, ModerationAction
from .alerts import sign_up_key
from .log import record


def _may(by, capability: str) -> None:
    if not can(by, capability):
        raise PermissionDenied


def sign_ups_accept(*, by, requests: list[SignUpRequest]) -> tuple[list[str], list[str]]:
    """Make the accounts ``requests`` asked for. Returns the names made and those taken since.

    Each in its own transaction, so a name taken meanwhile leaves the others made.
    """
    _may(by, Capability.MANAGE_SIGN_UPS)
    made, taken = [], []
    for asked in requests:
        try:
            with transaction.atomic():
                member = accept(asked)
                if member is None:
                    continue
                record(
                    by=by,
                    kind=ModerationAction.Kind.SIGN_UP_ACCEPTED,
                    target_label=member.username,
                    target_ref=f"user:{member.pk}",
                )
                alert_handled(sign_up_key(asked), by=by)
                tell_accepted(asked)
        except NameTaken:
            taken.append(asked.username)
            continue
        made.append(member.username)
    return made, taken


def sign_ups_refuse(*, by, requests: list[SignUpRequest], reason: str = "") -> list[str]:
    """Turn ``requests`` down, telling each applicant ``reason``. Returns the names turned down."""
    _may(by, Capability.MANAGE_SIGN_UPS)
    reason = reason.strip()
    turned_down = []
    for asked in requests:
        with transaction.atomic():
            if not refuse(asked, reason=reason):
                continue
            record(
                by=by,
                kind=ModerationAction.Kind.SIGN_UP_REFUSED,
                target_label=asked.username,
                target_ref=f"sign_up:{asked.pk}",
            )
            alert_handled(sign_up_key(asked), by=by)
        turned_down.append(asked.username)
    return turned_down


@transaction.atomic
def sign_up_settings_change(*, by, mode: str, reason_required: bool, closed_message: str) -> dict:
    """Save how people sign up here. Returns what changed, which is what the log keeps."""
    _may(by, Capability.MANAGE_SETTINGS)
    changes = sign_up_settings_save(
        mode=mode, reason_required=reason_required, closed_message=closed_message.strip()
    )
    if changes:
        logged = dict(changes)
        if "closed_message" in logged:
            # The old wording is on the page's history in nobody's interest; that it changed is.
            logged["closed_message"] = True
        record(
            by=by,
            kind=ModerationAction.Kind.SIGN_UP_SETTINGS_CHANGED,
            target_label="",
            data=logged,
        )
    return changes


@transaction.atomic
def email_domain_add(*, by, domain: str):
    """Refuse sign-ups from ``domain``. ``None`` if it already was."""
    _may(by, Capability.MANAGE_SIGN_UPS)
    block = email_domain_block(by=by, domain=domain)
    if block is not None:
        record(
            by=by,
            kind=ModerationAction.Kind.EMAIL_DOMAIN_BLOCKED,
            target_label=block.domain,
            target_ref=f"email_domain:{block.domain}",
        )
    return block


@transaction.atomic
def email_domain_remove(*, by, domain: str) -> bool:
    """Take sign-ups from ``domain`` again. Returns whether it was blocked."""
    _may(by, Capability.MANAGE_SIGN_UPS)
    lifted = email_domain_unblock(domain)
    if lifted:
        record(
            by=by,
            kind=ModerationAction.Kind.EMAIL_DOMAIN_UNBLOCKED,
            target_label=domain,
            target_ref=f"email_domain:{domain}",
        )
    return lifted


@transaction.atomic
def invite_make(*, by, expires_in: timedelta | None, max_uses: int | None) -> Invite:
    """Make an invitation for ``by`` to hand out."""
    _may(by, Capability.INVITE_USERS)
    invite = invite_create(by=by, expires_in=expires_in, max_uses=max_uses)
    record(
        by=by,
        kind=ModerationAction.Kind.INVITE_CREATED,
        target_label="",
        target_ref=f"invite:{invite.pk}",
        data={
            "expires_at": invite.expires_at.isoformat() if invite.expires_at else None,
            "max_uses": invite.max_uses,
        },
    )
    return invite


def may_withdraw(by, invite: Invite) -> bool:
    """Whoever answers sign-ups withdraws any invitation; whoever invites, their own."""
    if can(by, Capability.MANAGE_SIGN_UPS):
        return True
    return invite.created_by_id == by.pk and can(by, Capability.INVITE_USERS)


@transaction.atomic
def invite_withdraw(*, by, invite: Invite) -> bool:
    """Stop ``invite`` from making any more accounts. Returns whether it still could."""
    if not may_withdraw(by, invite):
        raise PermissionDenied
    withdrawn = invite_revoke(invite)
    if withdrawn:
        record(
            by=by,
            kind=ModerationAction.Kind.INVITE_REVOKED,
            target_label=invite.created_by_label,
            target_ref=f"invite:{invite.pk}",
        )
    return withdrawn


def withdraw_invites_of_the_uninvited(*, by, users) -> int:
    """Withdraw the open invitations of those in ``users`` who may no longer invite.

    Called by the role services after a change of role: a link outliving its
    maker's right to make it would keep opening the server in their name.
    Returns how many were withdrawn.
    """
    withdrawn = 0
    for user in users:
        forget_standing(user)
        if can(user, Capability.INVITE_USERS):
            continue
        for invite in Invite.objects.filter(created_by=user, revoked_at__isnull=True):
            if invite_revoke(invite):
                record(
                    by=by,
                    kind=ModerationAction.Kind.INVITE_REVOKED,
                    target_label=invite.created_by_label,
                    target_ref=f"invite:{invite.pk}",
                    data={"why": "role"},
                )
                withdrawn += 1
    return withdrawn


def sign_ups_drop(*, by, requests: list[SignUpRequest]) -> list[str]:
    """Delete ``requests`` whatever their state, writing to nobody. Returns the names dropped."""
    _may(by, Capability.MANAGE_SIGN_UPS)
    dropped = []
    for asked in requests:
        with transaction.atomic():
            if not drop(asked):
                continue
            record(
                by=by,
                kind=ModerationAction.Kind.SIGN_UP_DROPPED,
                target_label=asked.username,
                target_ref=f"sign_up:{asked.pk}",
            )
            alert_handled(sign_up_key(asked), by=by)
        dropped.append(asked.username)
    return dropped
