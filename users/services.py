"""Accounts made and erased: sign-ups asked for, then made or turned down, and erasure.

An account a moderator has not accepted is a :class:`~users.models.SignUpRequest`
and nothing else, so accepting one is the moment it is made, with the password
its applicant chose.
"""

from __future__ import annotations

from datetime import datetime

from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.hashers import make_password
from django.db import IntegrityError, transaction
from django.utils import timezone

from lists.services import hold_lists_of
from moviebuff.logs import log_evt

from .models import SIGN_UP_KEPT_FOR, SignUpRequest, get_or_create_profile


class NameTaken(Exception):
    """The name asked for has been taken since: there is no account left to make."""


def ask_to_join(
    *,
    username: str,
    email: str,
    raw_password: str,
    note: str = "",
    terms_accepted_at: datetime | None = None,
) -> SignUpRequest:
    """Keep a sign-up for a moderator to answer."""
    asked = SignUpRequest(
        username=username,
        email=email,
        password=make_password(raw_password),
        note=note,
        terms_accepted_at=terms_accepted_at,
    )
    asked.full_clean()
    asked.save()
    log_evt("sign_up.asked", username=username)
    return asked


@transaction.atomic
def accept(asked: SignUpRequest) -> AbstractBaseUser | None:
    """Make the account a sign-up asked for, and return its member.

    ``None`` when another moderator answered it meanwhile. Every request for the
    same name, whatever its case, is held while the account is made, so two
    moderators answering at once make one account between them.
    """
    User = get_user_model()
    same_name = SignUpRequest.objects.select_for_update().filter(username__iexact=asked.username)
    if asked.pk not in {request.pk for request in same_name.order_by("pk")}:
        return None
    if User.objects.filter(username__iexact=asked.username).exists():
        raise NameTaken(asked.username)
    member = User(username=asked.username, email=asked.email, password=asked.password)
    member.full_clean()
    try:
        with transaction.atomic():
            member.save()
    except IntegrityError as err:
        # An open sign-up that took the name in this very spelling between the
        # check and the save: the table is unique on the name as typed, so one
        # in another case is not caught here.
        if User.objects.filter(username__iexact=asked.username).exists():
            raise NameTaken(asked.username) from err
        raise
    if asked.terms_accepted_at is not None:
        profile = get_or_create_profile(member)
        profile.terms_accepted_at = asked.terms_accepted_at
        profile.save(update_fields=["terms_accepted_at"])
    asked.delete()
    log_evt("sign_up.accepted", username=member.username)
    return member


def expire_sign_ups(*, now: datetime | None = None) -> int:
    """Drop the sign-ups nobody has answered in :data:`SIGN_UP_KEPT_FOR`. Returns how many.

    A request holds its name against everyone and keeps an applicant's address;
    neither is for keeping once the moderators have let it lie, and asking again
    is one form away.
    """
    now = now or timezone.now()
    gone, _ = SignUpRequest.objects.filter(created_at__lt=now - SIGN_UP_KEPT_FOR).delete()
    if gone:
        log_evt("sign_up.expired", count=gone)
    return gone


def turn_down(asked: SignUpRequest) -> None:
    """Refuse a sign-up. Nothing of it was ever made, so nothing else goes."""
    asked.delete()
    log_evt("sign_up.turned_down", username=asked.username)


@transaction.atomic
def erase_account(user: AbstractBaseUser) -> None:
    """Delete ``user`` and all that is theirs: the one way to erase an account, admin or shell.

    Their lists are held still first. Deleting reads the account's posts before it
    deletes them, and a list the sweep published in between would be a post it does
    not know: the database refuses to delete the account, and the whole erasure
    rolls back. A publication under way finishes first; one after waits, then finds
    the list gone.
    """
    hold_lists_of(user)
    user.delete()
