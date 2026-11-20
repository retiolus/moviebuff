"""Where this server stands against the newest release, as the last check found it.

Read from the row the check on a clock keeps (``moderation.services.releases``):
a page never asks Codeberg itself. The version it compares is the one this
process runs, so a server upgraded since the last check reads as up to date
at once, before the check comes round again.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.core.cache import cache

from connectors.codeberg_releases import as_tuple
from moviebuff.version import Version, running_version
from notifications.alerts import release_detail, wants
from notifications.models import Notification

from .access import can
from .models import Capability, ReleaseCheck
from .services.releases import STATE_CACHE_KEY, base_of, notes_url, upgrading_url

logger = logging.getLogger(__name__)
# Read on every page of the administration, for the banner. The check forgets it
# when it writes; kept no longer than this where the cache is not shared with it.
STATE_KEPT_FOR = 600
MISSING = "missing"

OFF = "off"
UNCHECKED = "unchecked"
UNOFFICIAL = "unofficial"
UP_TO_DATE = "up_to_date"
AVAILABLE = "available"


@dataclass(frozen=True)
class Standing:
    state: str
    running: Version
    latest: str = ""
    security: bool = False
    upgrading: bool = False
    asked_at: datetime | None = None
    # Whether the last time Codeberg was asked, it answered.
    answered: bool = True

    @property
    def notes_url(self) -> str:
        return notes_url(self.latest) if self.latest else ""

    @property
    def upgrading_url(self) -> str:
        return upgrading_url(self.latest) if self.latest and self.upgrading else ""


def release_standing() -> Standing:
    """Return where this server stands, read from the last check."""
    running = running_version()
    if not settings.RELEASE_CHECK_ENABLED:
        return Standing(OFF, running)
    state = _last_check()
    if state is None or state.official is None:
        return Standing(
            UNCHECKED,
            running,
            asked_at=state.asked_at if state else None,
            answered=state.answered if state and state.asked_at else True,
        )
    common = {"asked_at": state.asked_at, "answered": state.answered}
    if not state.official:
        return Standing(UNOFFICIAL, running, **common)
    if state.latest and as_tuple(state.latest) > as_tuple(base_of(running)):
        return Standing(
            AVAILABLE,
            running,
            latest=state.latest,
            security=state.security,
            upgrading=state.upgrading,
            **common,
        )
    return Standing(UP_TO_DATE, running, latest=state.latest, **common)


def _last_check() -> ReleaseCheck | None:
    try:
        kept = cache.get(STATE_CACHE_KEY)
    except Exception:  # noqa: BLE001 - boundary: a cache that cannot be read is no reason to refuse a page
        logger.exception("Could not read the release check from the cache")
        kept = None
    if kept is not None:
        return None if kept == MISSING else kept
    state = ReleaseCheck.objects.filter(pk=1).first()
    try:
        cache.set(STATE_CACHE_KEY, state or MISSING, STATE_KEPT_FOR)
    except Exception:  # noqa: BLE001 - same boundary
        logger.exception("Could not keep the release check in the cache")
    return state


def release_banner_for(user) -> Standing | None:
    """Return the release to put atop the administration for ``user``, if any.

    Only to whoever is told of it: a manager of the server whose choice in
    Settings takes in this release.
    """
    if not can(user, Capability.MANAGE_SETTINGS):
        return None
    standing = release_standing()
    if standing.state != AVAILABLE:
        return None
    profile = getattr(user, "userprofile", None)
    detail = release_detail(standing.latest, security=standing.security)
    if profile is None or not wants(profile, Notification.ALERT_RELEASE, detail):
        return None
    return standing
