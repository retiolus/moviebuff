"""Guest accounts: a visitor's import kept a week, before or instead of signing up.

The browser's session names the account; it never signs in. Views a visitor may use as their
guest are wrapped in :func:`moviebuff.guest_access.member_or_guest`.
"""

from __future__ import annotations

import secrets
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.translation import get_language, ngettext
from django.utils.translation import gettext as _

from fedi.models import forget_account_blocks
from moviebuff.logs import log_evt
from moviebuff.throttle import client_address, within_rolling_budget
from moviebuff.time_zones import COOKIE_NAME, is_usable

from .models import GUEST_KEPT_FOR, RegistrationMode, Restriction, get_or_create_profile
from .selectors_sign_ups import GUEST_SESSION_KEY, registration_mode, sign_up_settings

DAY = 24 * 3600
# The name this browser's guest account will have, chosen before it exists: Plex knows it first.
GUEST_NAME_KEY = "guest_account_name"
# The box a visitor ticks to have their history kept, on every form that makes a guest.
KEEP_FIELD = "keep"


def door_open() -> bool:
    """Whether visitors may import before signing up: the moderators allow it, and sign-ups too."""
    gate = sign_up_settings()
    return gate.guest_recaps and registration_mode(gate) != RegistrationMode.CLOSED


def is_guest(user) -> bool:
    profile = getattr(user, "userprofile", None)
    return getattr(profile, "restriction", "") == Restriction.GUEST


def keep_label() -> str:
    """What a visitor agrees to by ticking :data:`KEEP_FIELD`."""
    days = GUEST_KEPT_FOR.days
    return ngettext(
        "Keep my history here for %(days)d day, for my recap and my account if I join.",
        "Keep my history here for %(days)d days, for my recap and my account if I join.",
        days,
    ) % {"days": days}


def refusal(request, *, making=None, spend=True) -> str:
    """Why this visitor may not have a guest account now, or ``""``; asking spends the budgets.

    ``making`` is the guest account being made, not counted among the day's; ``spend=False`` looks.
    """
    gate = sign_up_settings()
    address = client_address(request)
    per_address = ("recap:guests-from", address, gate.guest_imports_per_address)
    everybody = ("recap:guests", "all", gate.guest_imports_per_day)
    if not within_rolling_budget(*per_address, window=DAY, spend=False):
        return _("That is a lot of imports from one place today. Come back tomorrow.")
    made_lately = (
        get_user_model()
        .objects.filter(
            userprofile__restriction=Restriction.GUEST,
            date_joined__gt=timezone.now() - timedelta(days=1),
        )
        .exclude(pk=getattr(making, "pk", None))
        .count()
    )
    # Counted twice: a guest erased at once leaves no account to count.
    if made_lately >= gate.guest_imports_per_day or not within_rolling_budget(
        *everybody, window=DAY, spend=False
    ):
        return _("Too many people are trying this today. Come back tomorrow, or join now.")
    # Spent only once neither refuses: a refused visitor is charged nothing.
    if spend:
        within_rolling_budget(*per_address, window=DAY)
        within_rolling_budget(*everybody, window=DAY)
    return ""


def guest_name(request) -> str:
    """The name the visitor's guest account is made under, the same until it is made."""
    if not isinstance(request.session.get(GUEST_NAME_KEY), str):
        request.session[GUEST_NAME_KEY] = f"guest-{secrets.token_hex(8)}"
    return request.session[GUEST_NAME_KEY]


@transaction.atomic
def new_guest(request):
    """Make the hidden account a visitor's import goes to, and name it in their session."""
    guest = get_user_model()(username=guest_name(request), is_active=False)
    request.session.pop(GUEST_NAME_KEY)
    guest.set_unusable_password()
    guest.save()
    # The one the account holds: :func:`is_guest` reads it from there.
    profile = get_or_create_profile(guest)
    guest.userprofile = profile
    zone = request.COOKIES.get(COOKIE_NAME, "")
    profile.restriction = Restriction.GUEST
    profile.restriction_ends_at = timezone.now() + GUEST_KEPT_FOR
    profile.fedi_enabled = profile.fedi_discoverable = False
    profile.browser_time_zone = zone if is_usable(zone) else ""
    # What the worker writes for them is in the language they read the page in.
    profile.language = get_language() or ""
    profile.save(
        update_fields=[
            "restriction",
            "restriction_ends_at",
            "fedi_enabled",
            "fedi_discoverable",
            "browser_time_zone",
            "language",
        ]
    )
    transaction.on_commit(forget_account_blocks)
    # Named at once: rolled back, the name leads nowhere and is read as no guest.
    request.session[GUEST_SESSION_KEY] = guest.pk
    log_evt("guest.made")
    return guest


def acting(request):
    """The account a request acts for: the visitor's guest account, else whoever signed in."""
    return getattr(request, "guest", None) or request.user
