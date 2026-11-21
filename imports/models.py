"""An import in progress: what a member uploaded, and where each title landed.

An import is not one write but a conversation. The file is read, every title in
it is looked for in this catalogue — fetching what is missing — and what came
back is shown to the member before anything is written to their account. What
this holds is that middle state: the proposal, one row per title, until they
have said which parts of it are right.

The uploaded file itself is never kept. It is read once, on the way in, and what
it said becomes the rows below; a member's viewing history is not something to
leave lying in a directory.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models

from imports.sources import SOURCE_CHOICES
from moviebuff.catalogues import MOVIE, TV
from moviebuff.viewings import Held
from movies.utils import tmdb_poster_url

KIND_CHOICES = [(MOVIE, "Movie"), (TV, "Series")]


class ImportJob(models.Model):
    """One file a member handed over, and how far reading it has got."""

    # Reading the file and looking every title up are the two long steps, and
    # both happen off the request cycle. ``REVIEW`` is where it waits for the
    # member, which is the only state that lasts.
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
    # What the file was called on the member's machine. Shown back to them so an
    # import they left half-finished is recognisable when they return to it.
    filename = models.CharField(max_length=255, blank=True, default="")
    # How far the lookup has got, so a page opened while it runs can say so
    # rather than sit blank.
    scanned = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    stats = models.JSONField(default=dict, blank=True)
    # The member's own lists the file held, as :class:`~imports.sources.ListDraft`
    # fields, plus ``list`` once the list has been made here. Their titles are on
    # the items; a list is only made when those have been written.
    lists = models.JSONField(default=list, blank=True)
    # The source said it could not write everything out, so part of the member's
    # history may be missing from the file.
    partial = models.BooleanField(default=False)
    # What the file held that has nowhere to go here, counted by kind, which the
    # source words for the review page: ``{"emotions": 340}``.
    left_out = models.JSONField(default=dict, blank=True)
    # Why it stopped, in the member's language, ready to be shown.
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


class ImportItem(models.Model):
    """One title an export named, and what this catalogue made of it.

    Everything the source said is kept in columns rather than in a payload,
    because the review page reads all of it and a template must not have to open
    a document to draw a row.

    The match is the three nullable links. A film fills ``movie``; a series fills
    ``show``, and ``season`` as well when the entry was about one season of it —
    which is the normal shape of an anime, where each cour is its own title on
    the source's list. The show is filled either way, so the review page can group
    a series' seasons under it without opening each row's season to find out.
    """

    # Found beyond doubt: an identifier resolved it, or a title and a year that
    # match exactly and match nothing else. Ticked when the member arrives.
    MATCHED = "matched"
    # Found, but on something weaker than that. Left unticked, with the reason
    # shown, so agreeing to it is the member's act and not ours.
    DOUBTFUL = "doubtful"
    # Nothing here answers to it. The member can search for it by hand.
    UNMATCHED = "unmatched"
    APPLIED = "applied"
    # Everything it had to say was already true of this account. Kept visible so
    # a member reading the result is not left wondering where a title went.
    UNCHANGED = "unchanged"
    FAILED = "failed"
    STATE_CHOICES = [
        (MATCHED, "Matched"),
        (DOUBTFUL, "Needs confirmation"),
        (UNMATCHED, "Not found"),
        (APPLIED, "Applied"),
        (UNCHANGED, "Already recorded"),
        (FAILED, "Failed"),
    ]

    job = models.ForeignKey(ImportJob, on_delete=models.CASCADE, related_name="items")
    # The source's own name for this row, which is what makes importing the same
    # export twice land on the same rows instead of doubling them.
    source_ref = models.CharField(max_length=255)
    kind = models.CharField(max_length=5, choices=KIND_CHOICES)

    # --- What the source said -------------------------------------------------
    title = models.CharField(max_length=255)
    year = models.PositiveIntegerField(null=True, blank=True)
    # The catalogue numbers the source knew it by, provider to value.
    ids = models.JSONField(default=dict, blank=True)
    shelf = models.CharField(max_length=10, blank=True, default="")
    rating = models.FloatField(null=True, blank=True)
    review = models.TextField(blank=True, default="")
    watched_date = models.DateField(null=True, blank=True)
    rewatch = models.BooleanField(default=False)
    episodes_watched = models.PositiveIntegerField(default=0)
    episodes_total = models.PositiveIntegerField(default=0)
    # Which season of the series the source was counting, when it counts by
    # season. Kept as the source's own figure rather than resolved on the way in,
    # because the row is written before anything is looked up and the lookup runs
    # later, on a worker, from what is stored here.
    season_number = models.PositiveSmallIntegerField(null=True, blank=True)
    # Where this entry starts inside the season it matched. A source that numbers
    # each cour of an anime from one, laid over a season TMDB numbers straight
    # through, is two rows pointing at one season: without this both of them tick
    # its first episodes and the second cour is never recorded at all.
    episode_offset = models.PositiveIntegerField(default=0)
    # Which episodes of the season were seen, where the source said so one by one
    # instead of counting. Empty for a source that only counts, and read that way
    # downstream: a count is the first so many of the season, which is the right
    # reading of a list saying how far somebody got and the wrong one of a library
    # that knows exactly which files were played.
    episode_numbers = models.JSONField(default=list, blank=True)
    # Every viewing of a film the source logged one by one, as ``[reference, day]``
    # pairs, the day in ISO form or ``None``. See :attr:`imports.sources.Entry.viewings`.
    viewings = models.JSONField(default=list, blank=True)
    # The day each episode was first seen and the grades given to single episodes,
    # both keyed by the source's episode number written as text, since that is what
    # a JSON object's keys are.
    episode_days = models.JSONField(default=dict, blank=True)
    episode_ratings = models.JSONField(default=dict, blank=True)
    spoiler = models.BooleanField(default=False)
    # One episode the source could not place. See :attr:`imports.sources.Entry.lone_episode`.
    lone_episode = models.BooleanField(default=False)
    # The member's own lists this title is on, as ``[list reference, place, note]``.
    lists = models.JSONField(default=list, blank=True)

    # --- What this catalogue made of it --------------------------------------
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=UNMATCHED)
    # Whether the member is taking this one. Set by the scan — ticked for a
    # certain match, cleared for anything else — and theirs to change after.
    selected = models.BooleanField(default=False)
    movie = models.ForeignKey(
        "movies.Movie", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    show = models.ForeignKey(
        "tv.TvShow", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    season = models.ForeignKey(
        "tv.TvSeason", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # Why it is doubtful, or why it failed, in one readable line.
    note = models.CharField(max_length=255, blank=True, default="")
    # Why the entry rules hold it back until the member ticks it; blank when they do not.
    held = models.CharField(max_length=10, choices=Held.choices, blank=True, default="")
    # What applying it did, so the result page reports rather than guesses.
    outcome = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Series first and alphabetical within each kind, which is the order the
        # review page draws and the order a member scans for a title they doubt.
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
        """Return the catalogue row this item was matched to, or ``None``.

        The season when the entry was about one, the show when it was about the
        whole series, the film when it was a film.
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
    def spans(self) -> list[dict]:
        """Which stretch of its season a row starting part-way through lands on.

        Three of a media server's seasons can land on one of TMDB's, and the season's
        name alone would then say the same thing on all three rows.
        """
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
        """Whether the source says the member stopped part-way through.

        What the review page draws to explain a series it is only half importing:
        eleven episodes of twelve is not the same claim as the whole thing.
        """
        return bool(
            self.episodes_total
            and self.episodes_watched
            and self.episodes_watched < self.episodes_total
        )
