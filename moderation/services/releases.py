"""Whether a newer MovieBuff has been released, and telling whoever manages the server.

Asked of the official repository on Codeberg by a task on a clock, at most once
a day, and again as soon as a worker starts on another version than the one it
asked about, so that an upgrade is seen at once. Only a server running the
official code is told: one whose commit is not in the history of ``main`` runs
a fork, a branch, or code nobody published, and its operator knows better than
a release note what it is behind. Changes nobody committed do not count
against a commit of ``main``. ``RELEASE_CHECK_ENABLED`` off sends nothing to
Codeberg at all.

A release is announced once, by the newest one only — it is the one to upgrade
to — and as a security fix when any release between the server's and it says so
in its changelog. Its alerts say "resolved" once the server reaches it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from connectors import codeberg_releases
from connectors.codeberg_releases import Repository, as_tuple
from fedi.utils import absolute_url
from moviebuff.logs import log_evt
from moviebuff.mail import send_later
from moviebuff.version import REPOSITORY, UNRELEASED, Version, running_version
from notifications.alerts import release_detail, wants
from notifications.models import Notification
from notifications.services import alert_handled

from ..access import can
from ..models import AnnouncedRelease, Capability, ReleaseCheck
from .alerts import alert, holders_of

logger = logging.getLogger(__name__)

ASK_EVERY = timedelta(days=1)
# Where the pages keep the last check (moderation.selectors_releases), forgotten
# whenever it is written.
STATE_CACHE_KEY = "moderation:release_check"


@dataclass(frozen=True)
class Found:
    """What the repository said about the code this server runs."""

    official: bool
    latest: str = ""
    security: bool = False
    upgrading: bool = False


def base_of(version: Version) -> str:
    """Return the release a version is or runs past, ``0.0.0`` before any."""
    return version.release or UNRELEASED


def notes_url(version: str) -> str:
    return f"{REPOSITORY}/releases/tag/v{version}"


def upgrading_url(version: str) -> str:
    """Where a release's changelog says what to do before upgrading.

    The changelog as it stood at the release, opened at its first Upgrading:
    the newest release's own, or the nearest one before it that has one.
    Codeberg prefixes a heading's id with ``user-content-``, and a bare
    ``#upgrading`` scrolls nowhere.
    """
    return f"{REPOSITORY}/src/tag/v{version}/CHANGELOG.md#user-content-upgrading"


def release_key(version: str) -> str:
    return f"release:{version}"


def _repository() -> Repository:
    # The product alone: the request already shows Codeberg where it comes from,
    # and naming the server or its version would tell it more.
    return Repository.at(REPOSITORY, user_agent="MovieBuff")


def _is_due(state: ReleaseCheck, running: Version, now) -> bool:
    if state.asked_at is None or state.asked_for != str(running):
        return True
    return now - state.asked_at >= ASK_EVERY


def ask(running: Version, client=codeberg_releases) -> Found | None:
    """Ask the repository about ``running``; ``None`` when it could not tell.

    ``client`` is the connector, replaced in tests.
    """
    if not running.commit and not running.release:
        # Nothing to name the code by: there is nothing to ask about.
        return Found(official=False)
    repository = _repository()
    tags = client.release_tags(repository)
    if tags is None:
        return None
    if running.commit:
        official = client.on_main(repository, running.commit)
        if official is None:
            return None
    else:
        # Unpacked from a release archive, which names its tag and no commit.
        official = bool(running.release) and running.release in tags
    latest = max(tags, key=as_tuple, default="")
    base = as_tuple(base_of(running))
    if not official or not latest or as_tuple(latest) <= base:
        return Found(official=official, latest=latest)
    changelog = client.changelog_at(repository, latest)
    if changelog is None:
        return None
    read = codeberg_releases.sections(changelog)
    if latest not in read:
        log_evt("release.notes_missing", level="WARNING", version=latest)
    missed = [
        headings
        for version, headings in read.items()
        if base < as_tuple(version) <= as_tuple(latest)
    ]
    return Found(
        official=True,
        latest=latest,
        security=any("security" in headings for headings in missed),
        upgrading=any("upgrading" in headings for headings in missed),
    )


def check_for_release(*, now=None, client=codeberg_releases) -> str:
    """Ask about a newer release when due, and tell the server's managers of one.

    Returns what came of it: ``off``, ``not_due``, ``unanswered``, ``superseded``,
    ``unofficial``, ``up_to_date`` or ``available``.
    """
    if not settings.RELEASE_CHECK_ENABLED:
        return "off"
    now = now or timezone.now()
    running = running_version()
    settle_reached(running)
    with transaction.atomic():
        state, _made = ReleaseCheck.objects.select_for_update().get_or_create(pk=1)
        if not _is_due(state, running, now):
            return "not_due"
        # Written down before asking, so that an answer that brings the task
        # down is not asked for again in an hour.
        state.asked_at = now
        state.asked_for = str(running)
        state.answered = False
        state.save(update_fields=["asked_at", "asked_for", "answered"])
        transaction.on_commit(_forget_kept_state)
    # Asked outside any transaction: a slow Codeberg holds no lock.
    found = ask(running, client)
    if found is None:
        log_evt("release.unanswered", level="WARNING")
        return "unanswered"
    with transaction.atomic():
        state = ReleaseCheck.objects.select_for_update().get(pk=1)
        if state.asked_for != str(running):
            # Another version asked since, during an upgrade: its answer is the one to keep.
            return "superseded"
        state.answered = True
        state.official = found.official
        state.latest = found.latest
        state.security = found.security
        state.upgrading = found.upgrading
        state.save()
        transaction.on_commit(_forget_kept_state)
        if not found.official:
            return "unofficial"
        if not found.latest or as_tuple(found.latest) <= as_tuple(base_of(running)):
            return "up_to_date"
        _announce(found, running, now)
    return "available"


def _forget_kept_state() -> None:
    try:
        cache.delete(STATE_CACHE_KEY)
    except Exception:  # noqa: BLE001 - boundary: the pages read a day-old state at worst
        logger.exception("Could not forget the kept release check")


def _announce(found: Found, running: Version, now) -> None:
    """Tell the server's managers of ``found.latest``, unless they were told of it before."""
    _row, made = AnnouncedRelease.objects.get_or_create(
        version=found.latest, defaults={"security": found.security, "announced_at": now}
    )
    if not made:
        return
    detail = release_detail(found.latest, security=found.security)
    key = release_key(found.latest)
    # The health page says it all; whoever may change the settings without seeing
    # it is led to the settings, which the banner tops.
    told = alert(
        Notification.ALERT_RELEASE,
        key=key,
        url=reverse("moderation_health") + "#release-standing",
        detail=detail,
        unless=lambda user: not can(user, Capability.VIEW_DEVOPS),
    ) + alert(
        Notification.ALERT_RELEASE,
        key=key,
        url=reverse("moderation_settings"),
        detail=detail,
        unless=lambda user: can(user, Capability.VIEW_DEVOPS),
    )
    mailed = 0
    for user in holders_of(Capability.MANAGE_SETTINGS):
        profile = getattr(user, "userprofile", None)
        if profile is None or not wants(profile, Notification.ALERT_RELEASE, detail):
            continue
        mailed += send_later(
            to=user.email,
            template="moderation/mail/new_release",
            context={
                "version": found.latest,
                "security": found.security,
                "running": str(running),
                "notes": notes_url(found.latest),
                "upgrading": upgrading_url(found.latest) if found.upgrading else "",
                "settings_link": absolute_url(f"{reverse('settings')}?tab=notifications"),
                "server": settings.ACTIVITYPUB_DOMAIN.removeprefix("https://"),
            },
            language=profile.language,
            purpose="release.announced",
        )
    log_evt(
        "release.announced",
        version=found.latest,
        security=found.security,
        told=told,
        mailed=mailed,
    )


def settle_reached(running: Version) -> int:
    """Say "resolved" on the alerts of every release the server now runs or runs past."""
    base = as_tuple(base_of(running))
    settled = 0
    for version in AnnouncedRelease.objects.values_list("version", flat=True):
        if as_tuple(version) <= base:
            settled += alert_handled(release_key(version))
    return settled
