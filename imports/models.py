"""An import in progress: the proposal, one row per title, until the member says what is right.

The uploaded file is never kept: it is read once.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.text import normalize_newlines

from imports.sources import SOURCE_CHOICES
from moviebuff.catalogues import MOVIE, TV
from moviebuff.languages import language_field
from moviebuff.viewings import REVIEW_KEPT, Held
from movies.utils import tmdb_poster_url

KIND_CHOICES = [(MOVIE, "Movie"), (TV, "Series")]

# A step that has not moved for this long is offered to be started again: a batch takes seconds.
STALLED_AFTER = timedelta(minutes=3)

# Shorter than Plex keeps a PIN, so a PIN still offered here is one Plex has.
SIGN_IN_DEADLINE = timedelta(minutes=15)
# Two minutes before Plex forgets a PIN: a sign-in approved after the member left is ended then,
# its PIN read on until Plex forgets it.
LAST_LOOK = timedelta(minutes=28)
# Past this, a reading's stamp still standing is a worker that died.
READ_DEADLINE = timedelta(minutes=30)


class ImportJob(models.Model):
    """One file a member handed over, and how far reading it has got."""

    # Reading and looking up are off the request cycle; ``REVIEW`` is where it waits for the
    # member, between the batches they import, until they finish it.
    SCANNING = "scanning"
    REVIEW = "review"
    APPLYING = "applying"
    DONE = "done"
    FAILED = "failed"
    STATE_CHOICES = [
        (SCANNING, "Scanning"),
        (REVIEW, "Awaiting review"),
        (APPLYING, "Applying"),
        (DONE, "Done"),
        (FAILED, "Failed"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="import_jobs"
    )
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES)
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=SCANNING)
    # Shown back so a half-finished import is recognisable.
    filename = models.CharField(max_length=255, blank=True, default="")
    # How far the lookup has got, so a page opened meanwhile can say so.
    scanned = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    # How many titles the part being written holds: an open import is written a part at a time.
    writing = models.PositiveIntegerField(default=0)
    stats = models.JSONField(default=dict, blank=True)
    # The member's own lists as :class:`~imports.sources.ListDraft` fields, plus ``list`` once
    # made.
    lists = models.JSONField(default=list, blank=True)
    # The source could not write everything out: part of the history may be missing.
    partial = models.BooleanField(default=False)
    # What the scan is sure of is written at once, without a review: a guest's import.
    unreviewed = models.BooleanField(default=False)
    # Which parts could not be read and why, in the member's language, for a source that says.
    shortfall = models.TextField(blank=True, default="")
    # What the file held that has nowhere to go here, counted by kind: ``{"emotions": 340}``.
    left_out = models.JSONField(default=dict, blank=True)
    # Why it stopped, in the member's language.
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"ImportJob<{self.source}:{self.state}>"

    @property
    def is_running(self) -> bool:
        return self.state in (self.SCANNING, self.APPLYING)

    @property
    def is_stalled(self) -> bool:
        """Whether a running step has stopped moving: its worker died, or lost the task."""
        return self.is_running and timezone.now() - self.updated_at >= STALLED_AFTER


class ImportItem(models.Model):
    """One title an export named, and what this catalogue made of it.

    ``show`` is set for a series, and ``season`` too for one cour of an anime.
    """

    # Found beyond doubt (identifier, or an exact unique title and year): ticked on arrival.
    MATCHED = "matched"
    # Found on something weaker: left unticked with the reason, agreeing is the member's act.
    DOUBTFUL = "doubtful"
    # Nothing answers to it: the member can search by hand.
    UNMATCHED = "unmatched"
    APPLIED = "applied"
    # Everything it said was already true here: kept visible so a title does not seem lost.
    UNCHANGED = "unchanged"
    FAILED = "failed"
    # The member said not to import it; it stays listed, and can be taken back.
    LEFT_OUT = "left_out"
    STATE_CHOICES = [
        (MATCHED, "Matched"),
        (DOUBTFUL, "Needs confirmation"),
        (UNMATCHED, "Not found"),
        (APPLIED, "Applied"),
        (UNCHANGED, "Already recorded"),
        (FAILED, "Failed"),
        (LEFT_OUT, "Left out"),
    ]
    # Still waiting on the member: an open import is finished by hand until none is left.
    PENDING = (MATCHED, DOUBTFUL, UNMATCHED)
    WRITTEN = (APPLIED, UNCHANGED)

    job = models.ForeignKey(ImportJob, on_delete=models.CASCADE, related_name="items")
    # The source's own name for the row: importing the same export twice lands on the same rows.
    source_ref = models.CharField(max_length=255)
    kind = models.CharField(max_length=5, choices=KIND_CHOICES)

    title = models.CharField(max_length=255)
    year = models.PositiveIntegerField(null=True, blank=True)
    # The catalogue numbers the source knew it by, provider to value.
    ids = models.JSONField(default=dict, blank=True)
    # See :attr:`imports.sources.Entry.link`; ``https`` only.
    link = models.URLField(max_length=255, blank=True, default="")
    recorded_on = models.DateField(null=True, blank=True)
    shelf = models.CharField(max_length=10, blank=True, default="")
    rating = models.FloatField(null=True, blank=True)
    review = models.TextField(blank=True, default="")
    watched_date = models.DateField(null=True, blank=True)
    rewatch = models.BooleanField(default=False)
    episodes_watched = models.PositiveIntegerField(default=0)
    episodes_total = models.PositiveIntegerField(default=0)
    # The source's own season figure, unresolved: rows are written before the lookup, which runs
    # later on a worker.
    season_number = models.PositiveSmallIntegerField(null=True, blank=True)
    # Where this entry starts inside the matched season: two cours both numbered from one would
    # tick the same first episodes.
    episode_offset = models.PositiveIntegerField(default=0)
    # Episodes seen one by one; empty for a source that only counts, read as "the first so many"
    # downstream.
    episode_numbers = models.JSONField(default=list, blank=True)
    # Every logged viewing of a film as ``[reference, day]``, the day ISO or ``None``; see
    # :attr:`imports.sources.Entry.viewings`.
    viewings = models.JSONField(default=list, blank=True)
    # Day first seen and grade per episode, keyed by the source's episode number as text (JSON
    # keys).
    episode_days = models.JSONField(default=dict, blank=True)
    episode_ratings = models.JSONField(default=dict, blank=True)
    spoiler = models.BooleanField(default=False)
    # One episode the source could not place; see :attr:`imports.sources.Entry.lone_episode`.
    lone_episode = models.BooleanField(default=False)
    # See :attr:`imports.sources.Entry.whole`.
    whole = models.BooleanField(default=False)
    language = language_field()
    # The member's own lists this title is on, as ``[list reference, place, note]``.
    lists = models.JSONField(default=list, blank=True)

    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=UNMATCHED)
    # Whether the member takes this one: set by the scan, theirs to change.
    selected = models.BooleanField(default=False)
    # Matched by the member's own hand: the next import of the same source starts from it.
    picked = models.BooleanField(default=False)
    # Its places on the member's lists are written: each batch adds only the titles it wrote.
    listed = models.BooleanField(default=False)
    movie = models.ForeignKey(
        "movies.Movie", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    show = models.ForeignKey(
        "tv.TvShow", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    season = models.ForeignKey(
        "tv.TvSeason", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # Why it is doubtful, or failed, in one line.
    note = models.CharField(max_length=255, blank=True, default="")
    # Why the entry rules hold it back until the member ticks it; blank when they do not.
    held = models.CharField(max_length=10, choices=Held.choices, blank=True, default="")
    # What applying it did, so the result page reports rather than guesses.
    outcome = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Series first, then alphabetical: the order the review page draws.
        ordering = ["kind", "title", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["job", "source_ref"], name="uniq_import_item_per_job"),
            # A row names a film or a series, never both.
            models.CheckConstraint(
                condition=models.Q(movie__isnull=True) | models.Q(show__isnull=True),
                name="import_item_one_kind_of_match",
            ),
            # A season is a season of the show on the same row.
            models.CheckConstraint(
                condition=models.Q(season__isnull=True) | models.Q(show__isnull=False),
                name="import_item_season_under_its_show",
            ),
        ]
        indexes = [
            models.Index(fields=["job", "state"]),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"ImportItem<{self.title}:{self.state}>"

    @property
    def is_movie(self) -> bool:
        return self.kind == MOVIE

    @property
    def subject(self):
        """Return the catalogue row this item was matched to: season, else show, else film, or
        ``None``.
        """
        return self.season or self.show or self.movie

    @property
    def poster_url_thumb(self) -> str:
        """Return the matched title's poster at the size a review row draws it, or ``""``."""
        if self.movie:
            return tmdb_poster_url(self.movie.poster_path, size="w92")
        paths = [row.tmdb_poster_path for row in (self.season, self.show) if row]
        return tmdb_poster_url(next((path for path in paths if path), ""), size="w92")

    @property
    def needs_review(self) -> bool:
        return self.state in (self.DOUBTFUL, self.UNMATCHED)

    @property
    def is_pending(self) -> bool:
        return self.state in self.PENDING

    @property
    def review_cut(self) -> bool:
        """Whether the review is longer than an import keeps."""
        return len(normalize_newlines(self.review)) > REVIEW_KEPT

    @property
    def spans(self) -> list[dict]:
        """Which stretch of its season a row starting part-way through lands on."""
        if not self.season_id or not self.episode_offset:
            return []
        numbers = self.episode_numbers or range(1, self.episodes_watched + 1)
        if not numbers:
            return []
        return [
            {
                "season_number": self.season.season_number,
                "first": min(numbers) + self.episode_offset,
                "last": max(numbers) + self.episode_offset,
            }
        ]

    @property
    def is_partial(self) -> bool:
        """Whether the source says the member stopped part-way through, for the review page."""
        return bool(
            self.episodes_total
            and self.episodes_watched
            and self.episodes_watched < self.episodes_total
        )


class PlexSignIn(models.Model):
    """A member's way into their Plex account, for the minutes an import takes.

    Plex hands the token over once: it waits here for the worker, which wipes it before reading.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="plex_sign_in"
    )
    pin_id = models.CharField(max_length=32, blank=True, default="")
    token = models.CharField(max_length=200, blank=True, default="")
    opened_at = models.DateTimeField(null=True, blank=True)
    # Names and ids only: the worker asks plex.tv again how to reach them.
    servers = models.JSONField(default=list, blank=True)
    # The list was read: an account with no server is an empty one.
    listed = models.BooleanField(default=False)
    chosen = models.JSONField(default=list, blank=True)
    watchlist = models.BooleanField(default=True)
    # What the member marked on plex.tv itself: watched, graded, reviewed.
    account = models.BooleanField(default=True)
    # When a worker was asked to read, which the import panel says while it does.
    started_at = models.DateTimeField(null=True, blank=True)
    # Why the last reading stopped or left a server out, in the member's language.
    error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"PlexSignIn<{self.user_id}>"

    @property
    def is_open(self) -> bool:
        """Whether the PIN is still worth reading: Plex forgets it soon after."""
        return (
            bool(self.pin_id)
            and self.opened_at is not None
            and (timezone.now() - self.opened_at < SIGN_IN_DEADLINE)
        )

    @property
    def is_reading(self) -> bool:
        """Whether a worker is reading, judged against a deadline a killed one cannot clear."""
        return self.started_at is not None and timezone.now() - self.started_at < READ_DEADLINE
