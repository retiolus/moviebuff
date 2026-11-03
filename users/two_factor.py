"""Two-step sign-in: an authenticator app's codes, and single-use backup codes.

Optional for every member. Once it is on, a password alone no longer opens the
account: the sign-in asks for a code as well, from the app or from one of the
backup codes shown once when it was turned on. django-otp keeps the devices and
checks the codes, throttling a device that is handed too many wrong ones and
refusing a time code that was already used.
"""

import math
from base64 import b32encode
from datetime import datetime, timedelta

import segno
from django.conf import settings
from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django_otp import DEVICE_ID_SESSION_KEY, devices_for_user
from django_otp.oath import TOTP
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice
from django_otp.util import random_hex

from moviebuff.logs import log_evt
from moviebuff.throttle import within_rolling_budget

from .models import WrongAppCode

APP_DEVICE_NAME = "authenticator"
BACKUP_DEVICE_NAME = "backup"
BACKUP_CODE_COUNT = 10
# Below this many backup codes the member is told to make new ones now.
BACKUP_CODES_LOW = 3
# How many digits an app's codes have; a code of any other shape is a backup code.
APP_CODE_DIGITS = 6
# django-otp doubles the wait after every wrong code and caps it at a century,
# so somebody who knows the password could lock the owner's app for days by
# typing wrong codes. Counted no further than this, the wait stays under ten
# minutes; the budget of tries per account is what stops guessing.
FAILURES_COUNTED = 10
# Codes one account may be sent in a quarter of an hour from its settings, once
# the password has been given there, on top of what django-otp's own throttling
# of each device already refuses. A sign-in counts its tries per session instead,
# so somebody who knows the password cannot spend the owner's.
TRIES = 10
TRIES_WINDOW = 15 * 60
# Wrong app codes an account may be sent in any 24 hours. Past it, codes from the
# app are no longer looked at and only a backup code signs in: an app code is one
# of a million, and an unending trickle of guesses would get there in the end,
# while a backup code is one of a trillion. A right code does not reset it, or an
# attacker would get a fresh allowance after each of the owner's sign-ins.
APP_WRONG_PER_DAY = 20
APP_WRONG_WINDOW = timedelta(days=1)
# What the backup codes are made of (StaticToken.random_token): eight characters
# of lower-case base32. Anything else is no backup code and is never tried as one.
BACKUP_CODE_LENGTH = 8
BACKUP_CODE_ALPHABET = frozenset("abcdefghijklmnopqrstuvwxyz234567")
# Where the secret being set up waits, in the session that is setting it up.
PENDING_KEY = "two_factor_pending_key"


def has_two_factor(user) -> bool:
    return TOTPDevice.objects.filter(user=user, confirmed=True).exists()


def backup_codes_left(user) -> int:
    return StaticToken.objects.filter(device__user=user, device__confirmed=True).count()


def pending_device(session, user) -> TOTPDevice:
    """Return the device this session is setting up for ``user``, not saved yet.

    The secret lives in the session that asked for it and nowhere else: one
    that somebody else's session was shown can never become the second step,
    and reloading the page does not change it under an app that scanned it.
    """
    key = session.get(PENDING_KEY)
    if not key:
        key = random_hex(20)
        session[PENDING_KEY] = key
    return TOTPDevice(user=user, name=APP_DEVICE_NAME, key=key, confirmed=False)


def provisioning(device: TOTPDevice) -> dict:
    """What a member needs to put ``device`` in their app: the address, the QR code, the secret."""
    secret = b32encode(device.bin_key).decode().rstrip("=")
    return {
        "url": device.config_url,
        # Without a fixed size the drawing carries a viewBox, so the page can
        # shrink it to fit a phone instead of cutting its edge off.
        "qr_svg": segno.make(device.config_url, error="m").svg_inline(
            scale=5, dark="#000", light="#fff", omitsize=True
        ),
        "secret": " ".join(secret[i : i + 4] for i in range(0, len(secret), 4)),
        "issuer": settings.OTP_TOTP_ISSUER,
    }


def _normalised(code: str) -> str:
    return "".join(code.split()).replace("-", "").lower()


def _issue_backup_codes(user) -> list[str]:
    StaticDevice.objects.filter(user=user).delete()
    device = StaticDevice.objects.create(user=user, name=BACKUP_DEVICE_NAME, confirmed=True)
    codes = [StaticToken.random_token() for _ in range(BACKUP_CODE_COUNT)]
    StaticToken.objects.bulk_create(StaticToken(device=device, token=code) for code in codes)
    return codes


@transaction.atomic
def confirm_enrolment(user, device: TOTPDevice, code: str) -> list[str] | None:
    """Turn two-step sign-in on if ``code`` comes from ``device``'s app; return the backup codes.

    ``None`` when the code is wrong. The time step the code belonged to is
    kept, so the same code cannot sign in a second time.
    """
    token = _normalised(code)
    if not _is_app_code(token):
        return None
    totp = TOTP(device.bin_key, device.step, device.t0, device.digits, device.drift)
    if not totp.verify(int(token), device.tolerance):
        return None
    TOTPDevice.objects.filter(user=user).delete()
    WrongAppCode.objects.filter(user=user).delete()
    device.last_t = totp.t()
    device.confirmed = True
    device.save()
    log_evt("two_factor.on", user_id=user.pk)
    return _issue_backup_codes(user)


def end_other_sessions(user, *, keep: str | None, spare_verified: bool = False) -> int:
    """Sign ``user`` out everywhere but the session ``keep``. Returns how many ended.

    Turning the second step on is often the answer to a password somebody else
    learned; a session they opened with it would otherwise stay signed in. With
    ``spare_verified``, a session that passed the second step is left alone too:
    one opened since it went on is the member's, whatever its key became.
    """
    ended = 0
    for session in Session.objects.filter(expire_date__gt=timezone.now()).iterator():
        if session.session_key == keep:
            continue
        data = session.get_decoded()
        if data.get("_auth_user_id") != str(user.pk):
            continue
        if spare_verified and data.get(DEVICE_ID_SESSION_KEY):
            continue
        session.delete()
        ended += 1
    return ended


@transaction.atomic
def new_backup_codes(user) -> list[str]:
    """Replace ``user``'s backup codes; every code from before stops working."""
    codes = _issue_backup_codes(user)
    log_evt("two_factor.codes_renewed", user_id=user.pk)
    return codes


@transaction.atomic
def turn_off(user) -> bool:
    """Remove every device of ``user``. Returns whether two-step sign-in was on."""
    was_on = has_two_factor(user)
    TOTPDevice.objects.filter(user=user).delete()
    StaticDevice.objects.filter(user=user).delete()
    WrongAppCode.objects.filter(user=user).delete()
    if was_on:
        log_evt("two_factor.off", user_id=user.pk)
    return was_on


def _is_app_code(token: str) -> bool:
    return token.isascii() and token.isdigit() and len(token) == APP_CODE_DIGITS


def _is_backup_code(token: str) -> bool:
    return len(token) == BACKUP_CODE_LENGTH and set(token) <= BACKUP_CODE_ALPHABET


def _could_come_from(device, token: str) -> bool:
    """Say whether ``token`` has the shape of the codes ``device`` makes.

    A code is only ever handed to the device it could be from: a wrong one
    counts against the device that refused it, and an app's typo counted
    against the backup codes would leave them locked on the day they are needed.
    """
    if isinstance(device, TOTPDevice):
        return _is_app_code(token)
    return _is_backup_code(token)


def app_codes_closed(user) -> bool:
    """Say whether the app's codes are refused for now, after too many wrong ones."""
    since = timezone.now() - APP_WRONG_WINDOW
    return WrongAppCode.objects.filter(user=user, at__gte=since).count() >= APP_WRONG_PER_DAY


def forget_old_wrong_codes(*, now=None) -> int:
    """Delete the wrong app codes older than the day they count for. Returns how many."""
    cutoff = (now or timezone.now()) - APP_WRONG_WINDOW
    removed, _ = WrongAppCode.objects.filter(at__lt=cutoff).delete()
    return removed


def _count_wrong_app_code(user) -> None:
    now = timezone.now()
    WrongAppCode.objects.filter(user=user, at__lt=now - APP_WRONG_WINDOW).delete()
    WrongAppCode.objects.create(user=user, at=now)


def _counted(device):
    """Return ``device`` with its count of wrong codes held to ``FAILURES_COUNTED``."""
    if getattr(device, "throttling_failure_count", 0) > FAILURES_COUNTED:
        device.throttling_failure_count = FAILURES_COUNTED
        device.save(update_fields=["throttling_failure_count"])
    return device


def obstacle(user, code: str) -> tuple[str, datetime | None]:
    """Say what stands in the way of ``code`` before it is tried, for the refusal to name.

    ``("closed", None)`` when app codes are refused for the day, ``("locked",
    until)`` while the device it would go to waits after wrong codes, and
    ``("", None)`` when nothing does. django-otp makes each wrong code double the
    wait before the next is looked at, so a right code typed too soon is refused
    as if it were wrong; read before the code is tried, this tells the two apart.
    """
    token = _normalised(code)
    if _is_app_code(token) and app_codes_closed(user):
        return "closed", None
    until = [
        refusal["locked_until"]
        for device in devices_for_user(user, confirmed=True)
        if _could_come_from(device, token)
        for allowed, refusal in [_counted(device).verify_is_allowed()]
        if not allowed and refusal and "locked_until" in refusal
    ]
    return ("locked", max(until)) if until else ("", None)


@transaction.atomic
def verify_second_factor(user, code: str):
    """Return the device that accepts ``code`` for ``user``, or ``None``.

    The device the code could be from is asked, locked, and only while it is not
    throttled; a backup code is spent by being accepted.
    """
    token = _normalised(code)
    if not token:
        return None
    for device in devices_for_user(user, confirmed=True, for_verify=True):
        if not _could_come_from(device, token):
            continue
        is_app = isinstance(device, TOTPDevice)
        if is_app and app_codes_closed(user):
            continue
        allowed, _ = _counted(device).verify_is_allowed()
        if allowed and device.verify_token(token):
            return device
        if is_app and allowed:
            _count_wrong_app_code(user)
    return None


def within_tries(user) -> bool:
    """Spend one of ``user``'s tries at a code; say whether there was one left."""
    return within_rolling_budget("users:two-factor", user.pk, TRIES, window=TRIES_WINDOW)


def why_refused(in_the_way: tuple[str, datetime | None]) -> str:
    """Say why a code was refused, given what stood in its way (:func:`obstacle`)."""
    kind, locked = in_the_way
    if kind == "closed":
        return _(
            "Too many wrong codes from the app in the last day. Use one of your backup "
            "codes, or try again tomorrow."
        )
    if locked is None:
        return _("That code is not right, or was already used.")
    seconds = (locked - timezone.now()).total_seconds()
    if seconds <= 30:
        return _("Too soon after a wrong code. Wait a few seconds, then type the code again.")
    minutes = math.ceil(seconds / 60)
    return ngettext(
        "Too many wrong codes. Wait %(minutes)d minute, then type the code again.",
        "Too many wrong codes. Wait %(minutes)d minutes, then type the code again.",
        minutes,
    ) % {"minutes": minutes}
