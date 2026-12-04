"""What lets somebody sign up, as the moderators set it: the mode, invitations, blocked domains."""

from __future__ import annotations

import secrets
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import EmailDomainBlock, Invite, SignUpSettings
from .selectors_sign_ups import domain_spelling

# What the moderators may change of how people sign up, as the log names it.
SETTINGS_FIELDS = (
    "mode",
    "reason_required",
    "closed_message",
    "guest_recaps",
    "guest_imports_per_address",
    "guest_imports_per_day",
    "guest_titles",
)


def invite_create(*, by, expires_in: timedelta | None, max_uses: int | None) -> Invite:
    """Make an invitation link for ``by`` to hand out."""
    invite = Invite(
        code=secrets.token_urlsafe(12),
        created_by=by,
        created_by_label=by.get_username(),
        expires_at=timezone.now() + expires_in if expires_in else None,
        max_uses=max_uses,
    )
    invite.full_clean()
    invite.save()
    return invite


def invite_revoke(invite: Invite) -> bool:
    """Stop ``invite`` from making accounts. ``False`` if it already could not."""
    return bool(
        Invite.objects.filter(pk=invite.pk, revoked_at__isnull=True).update(
            revoked_at=timezone.now()
        )
    )


def email_domain_block(*, by, domain: str) -> EmailDomainBlock | None:
    """Refuse sign-ups from ``domain`` and below it. ``None`` if it already was."""
    block = EmailDomainBlock(
        domain=domain_spelling(domain), created_by=by, created_by_label=by.get_username()
    )
    block.full_clean(validate_unique=False)
    try:
        with transaction.atomic():
            block.save()
    except IntegrityError:
        return None
    return block


def email_domain_unblock(domain: str) -> bool:
    """Take sign-ups from ``domain`` again. Returns whether it was blocked."""
    gone, _ = EmailDomainBlock.objects.filter(domain=domain).delete()
    return bool(gone)


@transaction.atomic
def sign_up_settings_save(**fields) -> dict:
    """Save how people sign up. Returns what changed, as ``{field: [before, after]}``."""
    row = SignUpSettings.objects.select_for_update().filter(pk=1).first() or SignUpSettings(pk=1)
    before = {name: getattr(row, name) for name in SETTINGS_FIELDS}
    for name in SETTINGS_FIELDS:
        setattr(row, name, fields.get(name, before[name]))
    row.full_clean()
    row.save()
    return {
        name: [before[name], getattr(row, name)]
        for name in SETTINGS_FIELDS
        if before[name] != getattr(row, name)
    }
