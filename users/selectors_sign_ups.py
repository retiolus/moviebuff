"""Reading what decides who may sign up, and where a sign-up stands."""

from __future__ import annotations

import hashlib
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.db.models import Q, QuerySet
from django.utils import timezone

from .models import (
    CONFIRM_WITHIN,
    REFUSAL_SHOWN_FOR,
    SIGN_UP_KEPT_FOR,
    EmailDomainBlock,
    Invite,
    Restriction,
    SignUpRequest,
    SignUpSettings,
)
from .selectors_restrictions import is_held_back

# Where a browser keeps the guest account its visitor's import went to; it never signs in.
GUEST_SESSION_KEY = "guest_account"


def guest_in(request):
    """The guest account this browser holds, or ``None``; a signed-in member holds none."""
    if request.user.is_authenticated:
        return None
    return guest_of(request.session.get(GUEST_SESSION_KEY))


def guest_of(pk):
    """The guest account numbered ``pk``, as a session names it, or ``None``."""
    if not isinstance(pk, int):
        return None
    return (
        get_user_model()
        .objects.filter(pk=pk, userprofile__restriction=Restriction.GUEST)
        .select_related("userprofile")
        .first()
    )


def sign_up_settings() -> SignUpSettings:
    """The moderators' settings, or the defaults when they never saved any."""
    return SignUpSettings.objects.filter(pk=1).first() or SignUpSettings(pk=1)


def registration_mode(gate: SignUpSettings | None = None) -> str:
    """``open``, ``approval`` or ``closed``: the moderators' choice, else the environment's.

    ``gate`` is the settings when already read.
    """
    return (gate or sign_up_settings()).mode or settings.REGISTRATION_MODE


def email_domain(address: str) -> str:
    """The part of ``address`` after its ``@``, spelled as a block on it is kept."""
    return domain_spelling(address.rpartition("@")[2])


# The dots IDNA reads as a full stop, which an address may end its domain with.
DOTS = ".\u3002\uff0e\uff61"


def domain_spelling(domain: str) -> str:
    """``domain`` in lower case, without a final dot, and in ASCII for a name in another script.

    IDNA reads an ideographic or full-width dot as a full stop, so a final one is stripped too.
    """
    domain = domain.strip().rstrip(DOTS).lower()
    try:
        return domain.encode("idna").decode("ascii").rstrip(".")
    except UnicodeError:
        return domain


def mailbox(address: str) -> str:
    """``address`` as the mailbox it reaches: one spelling for every way of typing it.

    A quoted local part equals the unquoted one; IDNA folds full-width and invisible characters.
    """
    local, _sep, domain = address.strip().rpartition("@")
    if len(local) > 1 and local.startswith('"') and local.endswith('"'):
        local = re.sub(r"\\(.)", r"\1", local[1:-1])
    return f"{local.lower()}@{domain_spelling(domain)}"


def covering_domains(address: str) -> list[str]:
    """The domain of ``address`` and every one above it, nearest first."""
    labels = email_domain(address).split(".")
    return [".".join(labels[at:]) for at in range(len(labels))]


def blocked_email_domain(address: str) -> str:
    """The blocked domain that covers ``address``, itself or one above it, or ``""``."""
    candidates = covering_domains(address)
    found = set(
        EmailDomainBlock.objects.filter(domain__in=candidates).values_list("domain", flat=True)
    )
    return next((domain for domain in candidates if domain in found), "")


def usable_invite(code: str) -> Invite | None:
    """The invitation ``code`` names, if it can still make an account."""
    if not code or len(code) > Invite._meta.get_field("code").max_length:
        return None
    invite = Invite.objects.select_related("created_by").filter(code=code).first()
    if invite is None or not invite.usable() or not maker_may_invite(invite):
        return None
    return invite


def maker_may_invite(invite: Invite) -> bool:
    """Whether the member who made ``invite`` can still vouch for the accounts it makes.

    A member gone or held back vouches for nobody: invitations skip approval.
    """
    maker = invite.created_by
    return maker.is_active and not is_held_back(maker.pk)


def live_sign_ups(now=None) -> QuerySet[SignUpRequest]:
    """The requests still holding their name: none whose link or refusal has run out.

    Until the nightly sweep deletes the others, they are read as gone.
    """
    now = now or timezone.now()
    return (
        SignUpRequest.objects.exclude(
            Q(confirm_sent_at__lt=now - CONFIRM_WITHIN) & ~Q(confirm_token_hash="")
        )
        .exclude(refused_at__isnull=True, created_at__lt=now - SIGN_UP_KEPT_FOR)
        .exclude(refused_at__lt=now - REFUSAL_SHOWN_FOR)
    )


def guest_waits(guest) -> bool:
    """Whether a sign-up still on its way would take ``guest``'s imports over."""
    return live_sign_ups().filter(guest=guest, refused_at__isnull=True).exists()


def link_hash(token: str) -> str:
    """What is kept of a confirmation link's secret: enough to find its request, not to make it."""
    return hashlib.sha256(token.encode()).hexdigest()


def request_with_link(token: str) -> SignUpRequest | None:
    """The request still waiting for its address whose link carries ``token``."""
    if not token:
        return None
    return live_sign_ups().filter(confirm_token_hash=link_hash(token)).first()


def waiting_for_moderators() -> QuerySet[SignUpRequest]:
    """The requests a moderator has to answer: addresses confirmed, nobody's answer yet."""
    return live_sign_ups().filter(
        needs_approval=True, confirm_token_hash="", refused_at__isnull=True
    )


def sign_up_standing(username: str, raw_password: str) -> SignUpRequest | None:
    """The request that name and password are, if they are one and it still holds.

    Only with the password: where a name stands is nobody's business but its applicant's.
    """
    # Several, when two spellings of one name were asked for at the same moment.
    asked = list(live_sign_ups().filter(username__iexact=username or ""))
    if not asked:
        # Hashed all the same: a slower sign-in would reveal which names were asked for.
        make_password(raw_password or "")
        return None
    return next(
        (request for request in asked if check_password(raw_password or "", request.password)),
        None,
    )
