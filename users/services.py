"""Accounts made and erased: sign-ups asked for, then made or turned down, and erasure."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q
from django.dispatch import Signal
from django.urls import reverse
from django.utils import timezone

from fedi.utils import absolute_url
from lists.services import hold_lists_of
from moviebuff import mail
from moviebuff.logs import log_evt

from .models import (
    CONFIRM_WITHIN,
    REFUSAL_SHOWN_FOR,
    SIGN_UP_KEPT_FOR,
    AccountOrigin,
    Invite,
    RegistrationMode,
    Restriction,
    SignUpRequest,
    UserProfile,
    get_or_create_profile,
)
from .selectors_sign_ups import (
    blocked_email_domain,
    link_hash,
    live_sign_ups,
    maker_may_invite,
    registration_mode,
)

# Sent with the request as ``asked`` once it waits for nobody but a moderator.
sign_up_waiting = Signal()
# Sent with the new account as ``member`` when nobody on the staff let it in.
joined_unapproved = Signal()
# Sent with the new account as ``member`` and the guest account it takes over as ``guest``.
guest_joined = Signal()


class NameTaken(Exception):
    """The name asked for has been taken since: there is no account left to make."""


class InviteSpent(Exception):
    """The invitation ran out between the form and the request."""


@dataclass(frozen=True)
class Confirmation:
    """What confirming an address led to: the account, or a request left for a moderator."""

    member: AbstractBaseUser | None
    asked: SignUpRequest


def ask_to_join(
    *,
    username: str,
    email: str,
    raw_password: str,
    note: str = "",
    terms_accepted_at: datetime | None = None,
    language: str = "",
    needs_approval: bool = True,
    invite: Invite | None = None,
    invited_via: AbstractBaseUser | None = None,
    client_ip: str = "",
    guest: AbstractBaseUser | None = None,
    may_send=lambda: True,
) -> SignUpRequest:
    """Keep a sign-up, and send its applicant the link that confirms their address.

    An invitation use is held so two sign-ups cannot share its last; ``client_ip`` is shown nowhere.
    A ``guest`` account's imports go to the new account; its earlier sign-ups are dropped.
    """
    with transaction.atomic():
        _hold_the_name(username)
        if guest is not None:
            # Held against the sweep that erases a guest nobody signed up for.
            kept = (
                UserProfile.objects.select_for_update()
                .filter(user=guest, restriction=Restriction.GUEST)
                .values_list("pk", flat=True)
                .first()
            )
            if kept is not None:
                # A refusal stays to be read at sign-in.
                SignUpRequest.objects.filter(guest=guest, refused_at__isnull=True).delete()
            else:
                guest = None
        if invite is not None:
            invite = Invite.objects.select_for_update().get(pk=invite.pk)
            if not invite.usable() or not maker_may_invite(invite):
                raise InviteSpent(invite.pk)
            Invite.objects.filter(pk=invite.pk).update(uses=F("uses") + 1)
        asked = SignUpRequest(
            username=username,
            email=email,
            password=make_password(raw_password),
            note=note,
            terms_accepted_at=terms_accepted_at,
            language=language,
            needs_approval=needs_approval and invite is None,
            invite=invite,
            invited_via=invited_via,
            client_ip=client_ip[:45],
            guest=guest,
        )
        token = _new_link(asked) if mail.can_send() else ""
        asked.full_clean()
        asked.save()
        # Said on the request for the page that follows; never stored.
        asked.link_sent = bool(token) and may_send()
        if asked.link_sent:
            _write_the_link(asked, token)
        if asked.needs_approval and not asked.awaits_address:
            sign_up_waiting.send(sender=SignUpRequest, asked=asked)
    log_evt("sign_up.asked", username=username, invited=invite is not None)
    return asked


def _hold_the_name(username: str) -> None:
    """Make ``username`` this transaction's, however it is spelled, or say it is taken.

    The tables are unique on a name as typed: the case-folded lock makes concurrent sign-ups wait.
    """
    with connection.cursor() as cursor:
        # Folded as the database's case-blind lookups fold, so lock and lookup agree.
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(upper(%s)))", [username])
    same_name = SignUpRequest.objects.filter(username__iexact=username)
    same_name.exclude(pk__in=live_sign_ups().filter(username__iexact=username)).delete()
    taken = same_name.exists() or (
        get_user_model().objects.filter(username__iexact=username).exists()
    )
    if taken:
        unique = get_user_model()._meta.get_field("username").error_messages["unique"]
        raise ValidationError({"username": [ValidationError(unique, code="unique")]})


def _new_link(asked: SignUpRequest) -> str:
    token = secrets.token_urlsafe(32)
    asked.confirm_token_hash = link_hash(token)
    asked.confirm_sent_at = timezone.now()
    return token


def _server() -> str:
    return settings.ACTIVITYPUB_DOMAIN.removeprefix("https://")


def _write(asked: SignUpRequest, template: str, context: dict) -> None:
    mail.send_later(
        to=asked.email,
        template=f"users/mail/{template}",
        context={"server": _server(), "username": asked.username, **context},
        language=asked.language,
        purpose=f"sign_up.{template}",
    )


def _write_the_link(asked: SignUpRequest, token: str) -> None:
    link = absolute_url(reverse("sign_up_confirm", args=[token]))
    _write(asked, "confirm", {"link": link, "hours": int(CONFIRM_WITHIN.total_seconds() // 3600)})


def send_the_link_again(asked: SignUpRequest) -> bool:
    """Send a new link to a request still waiting for its address, voiding the old one.

    ``False`` once nothing waits for one.
    """
    if not mail.can_send():
        return False
    with transaction.atomic():
        fresh = live_request(asked.pk)
        if fresh is None or not fresh.awaits_address:
            return False
        token = _new_link(fresh)
        fresh.save(update_fields=["confirm_token_hash", "confirm_sent_at"])
        _write_the_link(fresh, token)
    log_evt("sign_up.link_sent_again", username=fresh.username)
    return True


def live_request(pk: int) -> SignUpRequest | None:
    """The request ``pk``, held for the rest of the transaction, if it still holds its name."""
    return live_sign_ups().select_for_update().filter(pk=pk).first()


@transaction.atomic
def confirm_address(token: str) -> Confirmation | None:
    """Take the link's word that its applicant has the address, and go on from there.

    ``None`` for a link that is not one, was replaced, or ran out.
    """
    if not token:
        return None
    asked = live_sign_ups().select_for_update().filter(confirm_token_hash=link_hash(token)).first()
    if asked is None:
        return None
    asked.confirm_token_hash = ""
    asked.email_confirmed_at = timezone.now()
    # What let the request skip the moderators may have closed since it was made.
    asked.needs_approval = asked.needs_approval or not _still_let_through(asked)
    asked.save(update_fields=["confirm_token_hash", "email_confirmed_at", "needs_approval"])
    log_evt("sign_up.address_confirmed", username=asked.username)
    if asked.needs_approval:
        sign_up_waiting.send(sender=SignUpRequest, asked=asked)
        return Confirmation(member=None, asked=asked)
    member = accept(asked)
    if member is not None:
        joined_unapproved.send(sender=SignUpRequest, member=member)
    return Confirmation(member=member, asked=asked)


def _still_let_through(asked: SignUpRequest) -> bool:
    """Whether a request that needs no moderator still needs none, as things stand now.

    Not when its invitation was withdrawn, the server closed, or its provider was blocked.
    """
    if blocked_email_domain(asked.email):
        return False
    if asked.invite_id:
        return asked.invite.revoked_at is None and maker_may_invite(asked.invite)
    return registration_mode() == RegistrationMode.OPEN


def settle(asked: SignUpRequest) -> AbstractBaseUser | None:
    """Make the account at once if nothing is left for its request to wait for."""
    if asked.awaits_address or asked.needs_approval:
        return None
    member = accept(asked)
    if member is not None:
        joined_unapproved.send(sender=SignUpRequest, member=member)
    return member


@transaction.atomic
def accept(asked: SignUpRequest) -> AbstractBaseUser | None:
    """Make the account a sign-up asked for, and return its member.

    ``None`` when the request is not open to answer. Same-name requests are held: one account.
    """
    User = get_user_model()
    same_name = SignUpRequest.objects.select_for_update().filter(username__iexact=asked.username)
    fresh = next((request for request in same_name.order_by("pk") if request.pk == asked.pk), None)
    if fresh is None or fresh.awaits_address or fresh.is_refused:
        return None
    if User.objects.filter(username__iexact=fresh.username).exists():
        raise NameTaken(fresh.username)
    member = User(username=fresh.username, email=fresh.email, password=fresh.password)
    member.full_clean()
    try:
        with transaction.atomic():
            member.save()
    except IntegrityError as err:
        # An open sign-up took the name in this spelling between check and save; the table is
        # unique on the name as typed, so another case is not caught here.
        if User.objects.filter(username__iexact=fresh.username).exists():
            raise NameTaken(fresh.username) from err
        raise
    inviter = fresh.invite.created_by if fresh.invite_id else fresh.invited_via
    if fresh.terms_accepted_at is not None or inviter is not None:
        profile = get_or_create_profile(member)
        profile.terms_accepted_at = fresh.terms_accepted_at
        profile.invited_by = inviter
        profile.save(update_fields=["terms_accepted_at", "invited_by"])
    # Only a sign-up leaves an origin: createsuperuser and the admin leave none.
    AccountOrigin.objects.create(user_id=member.pk, username=member.username, ip=fresh.client_ip)
    if fresh.guest_id:
        guest_joined.send(sender=SignUpRequest, member=member, guest=fresh.guest)
    fresh.delete()
    log_evt("sign_up.accepted", username=member.username)
    return member


def tell_accepted(asked: SignUpRequest) -> None:
    """Write to the applicant of ``asked`` that a moderator made their account."""
    _write(asked, "accepted", {"link": absolute_url(reverse("login"))})


@transaction.atomic
def refuse(asked: SignUpRequest, *, reason: str = "") -> bool:
    """Turn a sign-up down, kept a while to tell its applicant; ``False`` if it was not open."""
    fresh = live_request(asked.pk)
    if fresh is None or fresh.awaits_address or fresh.is_refused:
        return False
    fresh.refused_at = timezone.now()
    fresh.refusal_reason = reason.strip()
    fresh.full_clean()
    fresh.save(update_fields=["refused_at", "refusal_reason"])
    _write(fresh, "refused", {"reason": fresh.refusal_reason, "days": REFUSAL_SHOWN_FOR.days})
    log_evt("sign_up.turned_down", username=fresh.username)
    return True


def drop(asked: SignUpRequest) -> bool:
    """Delete a request in whatever state it is, writing to nobody. ``False`` if it was gone."""
    gone, _ = SignUpRequest.objects.filter(pk=asked.pk).delete()
    if gone:
        log_evt("sign_up.dropped", username=asked.username)
    return bool(gone)


def expire_sign_ups(*, now: datetime | None = None) -> int:
    """Drop the sign-ups past their time. Returns how many.

    A request holds its name and keeps an applicant's address, so neither is kept past its time.
    """
    now = now or timezone.now()
    gone, _ = SignUpRequest.objects.filter(
        (~Q(confirm_token_hash="") & Q(confirm_sent_at__lt=now - CONFIRM_WITHIN))
        | Q(refused_at__isnull=True, created_at__lt=now - SIGN_UP_KEPT_FOR)
        | Q(refused_at__lt=now - REFUSAL_SHOWN_FOR)
    ).delete()
    if gone:
        log_evt("sign_up.expired", count=gone)
    return gone


@transaction.atomic
def erase_account(user: AbstractBaseUser) -> None:
    """Delete ``user`` and all that is theirs: the one way to erase an account, admin or shell.

    Lists are held still first: one published mid-sweep makes the deletion refuse and roll back.
    """
    hold_lists_of(user)
    user.delete()
