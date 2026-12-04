"""A visitor's recap before signing up: a hidden guest account holds their import for a week.

The browser's session names the account; it never signs in. A sign-up takes its imports over.
"""

from __future__ import annotations

import datetime
import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from fedi.models import forget_account_blocks
from imports import services as imports
from imports import tasks as import_tasks
from imports.models import ImportJob
from moviebuff.logs import log_evt
from moviebuff.throttle import client_address, within_rolling_budget
from moviebuff.time_zones import COOKIE_NAME, is_usable
from users.models import GUEST_KEPT_FOR, RegistrationMode, Restriction, get_or_create_profile
from users.selectors_sign_ups import GUEST_SESSION_KEY, registration_mode, sign_up_settings
from users.services import erase_account

from .services import can_remake

DAY = 24 * 3600


def door_open() -> bool:
    """Whether visitors may import before signing up: the moderators allow it, and sign-ups too."""
    gate = sign_up_settings()
    return gate.guest_recaps and registration_mode(gate) != RegistrationMode.CLOSED


def recap_year(today: datetime.date) -> int:
    """The year a recap is made of today: last year's while it can still be made again."""
    return today.year - 1 if can_remake(today.year - 1, today) else today.year


def refusal(request) -> str:
    """Why this visitor may not import now, or ``""``; asking spends from the budgets."""
    gate = sign_up_settings()
    if not within_rolling_budget(
        "recap:guests-from", client_address(request), gate.guest_imports_per_address, window=DAY
    ):
        return _("That is a lot of imports from one place today. Come back tomorrow.")
    made_lately = (
        get_user_model()
        .objects.filter(
            userprofile__restriction=Restriction.GUEST,
            date_joined__gt=timezone.now() - timedelta(days=1),
        )
        .count()
    )
    # Counted twice: a guest erased at once leaves no account to count.
    if made_lately >= gate.guest_imports_per_day or not within_rolling_budget(
        "recap:guests", "all", gate.guest_imports_per_day, window=DAY
    ):
        return _("Too many people are trying this today. Come back tomorrow, or join now.")
    return ""


def _new_guest(request):
    """Make the hidden account a visitor's import is written to, erased after a week."""
    guest = get_user_model()(username=f"guest-{secrets.token_hex(8)}", is_active=False)
    guest.set_unusable_password()
    guest.save()
    profile = get_or_create_profile(guest)
    zone = request.COOKIES.get(COOKIE_NAME, "")
    profile.restriction = Restriction.GUEST
    profile.restriction_ends_at = timezone.now() + GUEST_KEPT_FOR
    profile.fedi_enabled = profile.fedi_discoverable = False
    profile.browser_time_zone = zone if is_usable(zone) else ""
    profile.save(
        update_fields=[
            "restriction",
            "restriction_ends_at",
            "fedi_enabled",
            "fedi_discoverable",
            "browser_time_zone",
        ]
    )
    transaction.on_commit(forget_account_blocks)
    return guest


def start(request, source_key: str, upload, *, filename: str, language: str) -> ImportJob:
    """Read a visitor's export into a new guest account, and send it to be looked up.

    Raises :class:`imports.services.UnreadableExport`, leaving no account behind.
    """
    with transaction.atomic():
        guest = _new_guest(request)
        job = imports.start(
            guest,
            source_key,
            upload,
            filename=filename,
            most=sign_up_settings().guest_titles,
            unreviewed=True,
        )
        transaction.on_commit(lambda: import_tasks.queue_scan(job, language))
    request.session[GUEST_SESSION_KEY] = guest.pk
    log_evt("guest.import_started", source=source_key, titles=job.total)
    return job


def erase(request, guest) -> None:
    """Erase a guest account at its visitor's word, and forget it in this browser."""
    erase_account(guest)
    request.session.pop(GUEST_SESSION_KEY, None)
    log_evt("guest.erased_by_visitor")


@transaction.atomic
def take_over(*, member, guest) -> None:
    """Give a new member the imports of the guest account they made, then erase it."""
    writing = imports.hand_over(guest, member)
    erase_account(guest)
    for job in writing:
        transaction.on_commit(lambda job=job: import_tasks.queue_apply(job))
    log_evt("guest.joined", imports=len(writing))
