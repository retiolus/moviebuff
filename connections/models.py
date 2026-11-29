"""A member's media server connection, and the raw events it sends here.

``pull_`` columns hold the backfill credential: a task argument would be kept by the broker.
"""

from __future__ import annotations

import secrets
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from moviebuff.viewings import Held

# Re-exported from :mod:`connections.known_services`: a connection's service belongs to the row.
from .known_services import JELLYFIN, SERVICE_CHOICES  # noqa: F401

# A stamp older than this means the worker died before its ``finally`` cleared it.
PULL_DEADLINE = timedelta(minutes=15)

# Jellyfin forgets a Quick Connect request after ten minutes: never show the code longer.
CODE_DEADLINE = timedelta(minutes=10)

# Longer than Quick Connect: the code is typed into a settings page on another machine.
BIND_DEADLINE = timedelta(minutes=15)

# No character that can be misread aloud or retyped wrong (0/O, 1/I/l).
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"

# Eight characters resist guessing within the window; the address spending them is public.
CODE_LENGTH = 8


def new_bind_code() -> str:
    """Return a fresh code for a member to carry to their media server."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def new_secret() -> str:
    """Return a fresh webhook secret.

    The URL carrying it is the only proof an inbound hook comes from the member's server.
    """
    return secrets.token_urlsafe(32)


class MediaServerConnection(models.Model):
    """One member's own media server, and what they let it write here.

    ``remote_user_id`` pairs one account: events naming another are refused.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="server_connections"
    )
    service = models.CharField(max_length=20, choices=SERVICE_CHOICES, default=JELLYFIN)
    # Shown back to the member only.
    label = models.CharField(max_length=60, blank=True, default="")
    # The hook's whole authentication: unique, replaceable, never editable.
    secret = models.CharField(max_length=64, unique=True, default=new_secret, editable=False)
    # Stamped by the first event, never by the member; clearing it re-pairs, never do it for them.
    remote_user_id = models.CharField(max_length=64, blank=True, default="")
    # Kept so the panel can name the paired account in words.
    remote_user_name = models.CharField(max_length=120, blank=True, default="")
    record_plays = models.BooleanField(default=True)
    record_marks = models.BooleanField(default=True)
    record_ratings = models.BooleanField(default=True)
    record_favourites = models.BooleanField(default=True)
    # A backfill, between the button and the worker.
    pull_url = models.URLField(max_length=200, blank=True, default="")
    # The one credential held here: cleared by :func:`connections.services.spend_credentials` before
    # the connector is built.
    pull_token = models.CharField(max_length=200, blank=True, default="")
    # Filled only when the key belongs to the whole server; empty: the token is asked whose it is.
    pull_user_id = models.CharField(max_length=64, blank=True, default="")
    # A key the member never types: Quick Connect, for members who cannot make an API key. The
    # secret can be traded for a token once approved: wiped by whoever spends it. 32: Plex's PIN.
    pull_code = models.CharField(max_length=32, blank=True, default="")
    pull_secret = models.CharField(max_length=128, blank=True, default="")
    # When the code was asked for; cleared when spent, given up or lapsed.
    pull_code_at = models.DateTimeField(null=True, blank=True)
    # Plex: a sign-in (``pull_secret`` at ``pull_code_at``) to put the webhook on, or take it off.
    leaving = models.BooleanField(default=False)
    # A code that travels the other way: the plugin spends it here for the address to post to. Their
    # server never has to be reachable from here.
    bind_code = models.CharField(max_length=16, blank=True, default="")
    # When it was minted; cleared when spent or lapsed.
    bind_code_at = models.DateTimeField(null=True, blank=True)
    # Where the member reads this server: never dialled, so judged by
    # :func:`connections.browse.safe_browse_url`. A char field: a URL validator refuses home hosts.
    browse_url = models.CharField(max_length=200, blank=True, default="")
    # Cleared by the worker's ``finally``, and read against a deadline for a worker killed outright.
    pull_started_at = models.DateTimeField(null=True, blank=True)
    # Why the last fetch stopped, in the member's language; the failure happens in a worker.
    pull_error = models.TextField(blank=True, default="")
    # When anything last arrived: tells a quiet connection from one never wired up.
    last_event_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            # One per service per member: two would pair the same remote account and write every
            # viewing twice.
            models.UniqueConstraint(
                fields=["user", "service"], name="uniq_server_connection_per_service"
            ),
            # Two live codes with one string would open the wrong account. Conditional: empty
            # defaults must not collide.
            models.UniqueConstraint(
                fields=["bind_code"],
                condition=~models.Q(bind_code=""),
                name="uniq_live_bind_code",
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"MediaServerConnection<{self.service}:{self.user_id}>"

    @property
    def is_pulling(self) -> bool:
        """Whether a backfill is on its way to a worker or running in one.

        Expires against :data:`PULL_DEADLINE`: a killed worker never clears the stamp.
        """
        if self.pull_started_at is None:
            return False
        return timezone.now() - self.pull_started_at < PULL_DEADLINE

    @property
    def is_pairing(self) -> bool:
        """Whether a Quick Connect code is out and still worth typing."""
        if self.pull_code_at is None:
            return False
        return timezone.now() - self.pull_code_at < CODE_DEADLINE

    @property
    def is_binding(self) -> bool:
        """Whether a binding code is out and still worth typing."""
        if self.bind_code_at is None:
            return False
        return timezone.now() - self.bind_code_at < BIND_DEADLINE

    @property
    def pull_went_quiet(self) -> bool:
        """Whether a fetch was asked for and then never said anything at all."""
        return self.pull_started_at is not None and not self.is_pulling


class InboxEvent(models.Model):
    """A webhook as it arrived, stored before anybody has read it.

    The view only stores and answers; parsing, matching and writing happen in a task.
    """

    RECEIVED = "received"
    PROCESSED = "processed"
    # Understood and not written: an event not acted on, or switched off.
    IGNORED = "ignored"
    # Understood, nothing here to attach it to; the member can act, so not a failure.
    UNRESOLVED = "unresolved"
    FAILED = "failed"
    # Translated: drawn beside sentences in the member's language.
    STATUS_CHOICES = [
        (RECEIVED, _("Received")),
        (PROCESSED, _("Processed")),
        (IGNORED, _("Ignored")),
        (UNRESOLVED, _("Unresolved")),
        (FAILED, _("Failed")),
    ]

    connection = models.ForeignKey(
        MediaServerConnection, on_delete=models.CASCADE, related_name="events"
    )
    body = models.TextField()
    headers = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=RECEIVED)
    summary = models.CharField(max_length=255, blank=True, default="")
    outcome = models.CharField(max_length=255, blank=True, default="")
    # Why a known title waits for the member; blank when unknown.
    held = models.CharField(max_length=10, choices=Held.choices, blank=True, default="")
    retry_count = models.PositiveIntegerField(default=0)
    # What TMDB found under the arrival name: a page may not ask TMDB, a worker may.
    candidates = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            # One connection's rows still waiting on somebody.
            models.Index(fields=["connection", "status"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"InboxEvent<{self.connection_id}:{self.status}>"


class TitleLink(models.Model):
    """What a member said a title on their media server is.

    Held per connection: another server can number the same series its own way.
    """

    connection = models.ForeignKey(
        MediaServerConnection, on_delete=models.CASCADE, related_name="links"
    )
    key = models.CharField(max_length=255)
    # Where the server files it, empty for a film.
    series_key = models.CharField(max_length=255, blank=True, default="")
    season_number = models.PositiveIntegerField(null=True, blank=True)
    episode_number = models.PositiveIntegerField(null=True, blank=True)
    movie = models.ForeignKey(
        "movies.Movie",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="title_links",
    )
    show = models.ForeignKey(
        "tv.TvShow", null=True, blank=True, on_delete=models.CASCADE, related_name="title_links"
    )
    season = models.ForeignKey(
        "tv.TvSeason", null=True, blank=True, on_delete=models.CASCADE, related_name="title_links"
    )
    episode = models.ForeignKey(
        "tv.TvEpisode", null=True, blank=True, on_delete=models.CASCADE, related_name="title_links"
    )
    offset = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "key"], name="uniq_title_link_per_connection"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        movie__isnull=False,
                        show__isnull=True,
                        season__isnull=True,
                        episode__isnull=True,
                    )
                    | models.Q(
                        movie__isnull=True,
                        show__isnull=False,
                        season__isnull=True,
                        episode__isnull=True,
                    )
                    | models.Q(
                        movie__isnull=True,
                        show__isnull=True,
                        season__isnull=False,
                        episode__isnull=True,
                    )
                    | models.Q(
                        movie__isnull=True,
                        show__isnull=True,
                        season__isnull=True,
                        episode__isnull=False,
                    )
                ),
                name="title_link_names_one_thing",
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"TitleLink<{self.connection_id}:{self.key}>"
