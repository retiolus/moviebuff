"""Catalogue, identity and tracking for TV shows, seasons and episodes.

The movie catalogue is anchored on TMDB, and so is this one: identity is the one
thing two federated catalogues have to agree on. Everything a source numbers its
own way — season and episode numbers, absolute ordering — is kept strictly apart
from that identity, in :class:`TvSourceNumbering`, as display data that never
decides what a member tracks and never reaches the wire.

Phase 0 lays the schema and the resolver. No URL, no signal and no ActivityPub
type is wired to any of it yet; the federation-facing tables exist only so the
whole shape settles in one migration.
"""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.urls import reverse

# Aliased: this module already has a ``SOURCE_CHOICES``, for where a *viewing*
# came from. Where the pairing of an *id* came from is a different question with
# a different set of answers, and the two must not be spelled alike here.
from moviebuff.catalogues import SOURCE_CHOICES as ID_SOURCE_CHOICES
from moviebuff.catalogues import SOURCE_PEER as ID_SOURCE_PEER
from moviebuff.viewings import SOURCE_CHOICES, SOURCE_MANUAL, SOURCE_MAX_LENGTH
from movies.utils import tmdb_poster_url

# The order an episode list is presented in. The token names a source and its
# scheme together, because one source can expose several (TheTVDB aired vs DVD).
# Only ``tmdb_aired`` is canonical; the rest are display projections laid over the
# canonical episodes through TvSourceNumbering, and none of them reaches the wire.
TMDB_AIRED = "tmdb_aired"
TVDB_AIRED = "tvdb_aired"
TVDB_DVD = "tvdb_dvd"
ABSOLUTE = "absolute"
SCENE = "scene"
ORDERING_SCHEME_CHOICES = [
    (TMDB_AIRED, "TMDB aired"),
    (TVDB_AIRED, "TheTVDB aired"),
    (TVDB_DVD, "TheTVDB DVD"),
    (ABSOLUTE, "Absolute"),
    (SCENE, "Scene"),
]

# Where a subject is catalogued outside this server. ``tmdb`` and ``tmdb_episode``
# are the canonical anchors: they live on the rows themselves (TvShow.tmdb_id,
# TvEpisode.tmdb_episode_id), and identity stays single-homed only if they never
# also appear on :class:`TvExternalId`. They are kept as constants — the resolver
# routes them to the row anchors — but they are NOT in PROVIDER_CHOICES, and a DB
# constraint forbids them on the secondary table. Every other id is a secondary
# one held there, serving dedup and the external scrobble seam at once.
PROVIDER_TMDB = "tmdb"
PROVIDER_TMDB_EPISODE = "tmdb_episode"
PROVIDER_IMDB = "imdb"
PROVIDER_TVDB = "tvdb"
PROVIDER_TVDB_EPISODE = "tvdb_episode"
PROVIDER_TVMAZE = "tvmaze"
PROVIDER_TRAKT = "trakt"
PROVIDER_MAL = "mal"
PROVIDER_ANIDB = "anidb"
PROVIDER_ANILIST = "anilist"
PROVIDER_KITSU = "kitsu"
# The canonical anchors are deliberately excluded (see above).
CANONICAL_PROVIDERS = (PROVIDER_TMDB, PROVIDER_TMDB_EPISODE)
PROVIDER_CHOICES = [
    (PROVIDER_IMDB, "IMDb"),
    (PROVIDER_TVDB, "TheTVDB"),
    (PROVIDER_TVDB_EPISODE, "TheTVDB episode"),
    (PROVIDER_TVMAZE, "TVmaze"),
    (PROVIDER_TRAKT, "Trakt"),
    (PROVIDER_MAL, "MyAnimeList"),
    (PROVIDER_ANIDB, "AniDB"),
    (PROVIDER_ANILIST, "AniList"),
    (PROVIDER_KITSU, "Kitsu"),
]

# Where a viewing came from lives in :mod:`moviebuff.viewings`, shared with the
# movie side: a viewing read out of one exported file is the same kind of fact
# whether it names a film or a series, and two lists that happen to agree are
# how a source ends up recorded under one name here and another name there.


def _exactly_one_subject():
    """Return the check that exactly one of show/season/episode is set."""
    return (
        models.Q(show__isnull=False, season__isnull=True, episode__isnull=True)
        | models.Q(show__isnull=True, season__isnull=False, episode__isnull=True)
        | models.Q(show__isnull=True, season__isnull=True, episode__isnull=False)
    )


def _rating_range():
    """Return the check that a rating, when given, sits within 0–5."""
    return models.Q(rating__isnull=True) | models.Q(rating__gte=0.0, rating__lte=5.0)


class SubjectMixin:
    """Shared behaviour for a row that names exactly one show, season or episode.

    The database enforces the rule with a CheckConstraint; this adds the reverse
    reading — which level a row is about — and a guard that fails early with a
    readable message rather than a raw constraint violation.
    """

    @property
    def subject(self):
        """Return the show, season or episode this row is about, or ``None``."""
        return self.episode or self.season or self.show

    @property
    def level(self):
        """Return ``"show"``, ``"season"``, ``"episode"`` or ``None``."""
        if self.episode_id is not None:
            return "episode"
        if self.season_id is not None:
            return "season"
        if self.show_id is not None:
            return "show"
        return None

    def _validate_subject(self):
        chosen = [self.show_id, self.season_id, self.episode_id]
        if sum(fk is not None for fk in chosen) != 1:
            raise ValidationError("Exactly one of show, season or episode must be set.")


class TvShow(models.Model):
    """A series, anchored on TMDB the way :class:`~movies.models.Movie` is."""

    tmdb_id = models.IntegerField(null=True, blank=True, unique=True)
    title = models.CharField(max_length=255, blank=True, default="")
    original_title = models.CharField(max_length=255, blank=True, default="")
    overview = models.TextField(blank=True, default="")
    first_air_date = models.DateField(null=True, blank=True)
    # What TMDB says is coming, not what is catalogued: a returning show has a
    # next episode dated long before its season is opened here.
    next_air_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=40, blank=True, default="")
    episode_runtime = models.PositiveIntegerField(null=True, blank=True)
    original_language = models.CharField(max_length=20, blank=True, default="")
    # Read, never joined on — the same shape a film keeps its own in.
    production_countries = models.JSONField(default=list, blank=True)
    networks = models.JSONField(default=list, blank=True)
    genres = models.JSONField(default=list, blank=True)
    tmdb_poster_path = models.TextField(blank=True, default="")
    tmdb_vote_average = models.FloatField(null=True, blank=True)
    tmdb_vote_count = models.IntegerField(null=True, blank=True)
    # The unified anime profile: a flag, not a separate type. NeoDB folds anime
    # into a TV season, so a separate type would federate as one for no gain.
    is_anime = models.BooleanField(default=False)
    # The scheme the canonical episode numbers are recorded in — almost always
    # TMDB aired. A member may project a different one for display; that choice
    # lives in a view setting, never here, and never changes what is stored.
    ordering_scheme = models.CharField(
        max_length=20, choices=ORDERING_SCHEME_CHOICES, default=TMDB_AIRED
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["title", "pk"]

    def __str__(self):  # pragma: no cover - trivial
        return self.title or f"TvShow<{self.pk}>"

    def get_absolute_url(self):
        return reverse("tv_show", args=[self.pk])

    @property
    def poster_url_card(self):
        # The size a poster grid draws at, matching ``Movie.poster_url_card`` so a
        # show and a film sit the same on a shared shelf.
        return tmdb_poster_url(self.tmdb_poster_path, size="w342")


class TvSeason(models.Model):
    """A season, anchored on ``(show, season_number)``.

    TMDB gives a season no identifier that can be dereferenced on its own, and
    never an IMDb one, so its identity is its place under its show.
    """

    show = models.ForeignKey(TvShow, on_delete=models.CASCADE, related_name="seasons")
    season_number = models.PositiveIntegerField()
    name = models.CharField(max_length=255, blank=True, default="")
    overview = models.TextField(blank=True, default="")
    air_date = models.DateField(null=True, blank=True)
    tmdb_poster_path = models.TextField(blank=True, default="")
    # How many episodes TMDB says the season holds, kept apart from how many rows
    # are catalogued. Episodes ingest lazily, so a member can watch what has been
    # opened while more exist; progress must count against this, not the rows, or
    # a half-browsed show reads as complete. Zero when TMDB has not said.
    episode_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["show", "season_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["show", "season_number"], name="uniq_tv_season_per_show"
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.show_id}:S{self.season_number}"

    def get_absolute_url(self):
        return reverse("tv_season", args=[self.show_id, self.season_number])


class TvEpisode(models.Model):
    """An episode, the canonical unit a viewing is tracked against."""

    season = models.ForeignKey(TvSeason, on_delete=models.CASCADE, related_name="episodes")
    tmdb_episode_id = models.IntegerField(null=True, blank=True, unique=True)
    episode_number = models.PositiveIntegerField()
    name = models.CharField(max_length=255, blank=True, default="")
    overview = models.TextField(blank=True, default="")
    air_date = models.DateField(null=True, blank=True)
    tmdb_still_path = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["season", "episode_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["season", "episode_number"], name="uniq_tv_episode_per_season"
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.season_id}:E{self.episode_number}"

    def get_absolute_url(self):
        return reverse("tv_episode", args=[self.pk])

    @property
    def show(self):
        return self.season.show


def subject_field(subject):
    """Return the trio-of-FK field naming a catalogue object's level.

    The tracking tables (:class:`TvShelf`, :class:`TvWatch`) reach a show,
    season or episode through one of three nullable columns; a write or a read
    keyed on a catalogue object needs to know which. ``"show"``, ``"season"``
    or ``"episode"`` — the same words :attr:`SubjectMixin.level` reports.
    """
    if isinstance(subject, TvEpisode):
        return "episode"
    if isinstance(subject, TvSeason):
        return "season"
    if isinstance(subject, TvShow):
        return "show"
    raise TypeError(f"{subject!r} is not a TV subject")


class TvExternalId(SubjectMixin, models.Model):
    """A stable id another catalogue gives this show, season or episode.

    Generalises :class:`~movies.models.MovieAlias`: two catalogues agree only on
    an identifier neither of them owns, so recording a pairing once is what lets
    it resolve without asking again. The same rows carry the ids an external
    scrobble arrives numbered by, which is why identity is kept apart from the
    display numbering in :class:`TvSourceNumbering`.
    """

    show = models.ForeignKey(
        TvShow,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="external_ids",
    )
    season = models.ForeignKey(
        TvSeason,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="external_ids",
    )
    episode = models.ForeignKey(
        TvEpisode,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="external_ids",
    )
    provider = models.CharField(max_length=20, choices=PROVIDER_CHOICES)
    value = models.CharField(max_length=255)
    # Who paired the id with this subject, which is what settles a disagreement —
    # see :func:`moviebuff.catalogues.outranks`. Weakest by default, so a writer
    # that does not say where it got a pairing cannot pin it down for good.
    source = models.CharField(max_length=20, choices=ID_SOURCE_CHOICES, default=ID_SOURCE_PEER)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["provider", "value"]
        constraints = [
            models.CheckConstraint(
                condition=_exactly_one_subject(), name="tv_external_id_one_subject"
            ),
            # An id names one thing: filing the same (provider, value) against a
            # second subject is refused, which is what makes resolution certain.
            models.UniqueConstraint(fields=["provider", "value"], name="uniq_tv_external_id"),
            # The canonical anchors live on the rows; keeping them off the
            # secondary table is what makes identity single-homed.
            models.CheckConstraint(
                condition=~models.Q(provider__in=CANONICAL_PROVIDERS),
                name="tv_external_id_no_canonical_anchor",
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.provider}:{self.value}"

    def clean(self):
        self._validate_subject()


class TvSourceNumbering(models.Model):
    """One source's numbering of a canonical episode, for display only.

    The tracked unit is always the canonical (TMDB) episode. This records what a
    source calls it — TheTVDB S11E3 for what TMDB airs as S10E1 — so a view can
    show either numbering without a second copy of the episode, and a scrobble
    numbered a source's way resolves back to the same canonical row. It never
    reaches the wire and never decides what a member tracks.
    """

    episode = models.ForeignKey(
        TvEpisode, on_delete=models.CASCADE, related_name="source_numberings"
    )
    ordering_scheme = models.CharField(max_length=20, choices=ORDERING_SCHEME_CHOICES)
    season_number = models.PositiveIntegerField(null=True, blank=True)
    episode_number = models.PositiveIntegerField(null=True, blank=True)
    absolute_number = models.PositiveIntegerField(null=True, blank=True)
    # A source may sit a fixed distance from the canonical numbering (TheTVDB's
    # +1 day, an absolute-order offset). Stored so a projection can account for
    # it; never used to match, so it can never pull a scrobble onto a neighbour.
    offset = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["episode", "ordering_scheme"]
        constraints = [
            models.UniqueConstraint(
                fields=["episode", "ordering_scheme"], name="uniq_tv_source_numbering"
            ),
        ]
        indexes = [
            # How a positional last-resort resolve reads it: a scheme and its
            # numbers, narrowed to a show through the episode.
            models.Index(fields=["ordering_scheme", "season_number", "episode_number"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.episode_id}:{self.ordering_scheme}"


class TvShelf(SubjectMixin, models.Model):
    """A member's current standing on a show, season or episode.

    The lasting opinion — where it sits and the grade for the thing as a whole —
    as opposed to :class:`TvWatch`, which records one viewing. One current row
    per member and subject. Mirrors ``Watchlist`` against ``Watched`` for movies;
    a season's progress is derived from the episode viewings, never counted here.
    """

    # The standing a member sets by hand, spelled the way a movie spells it:
    # "watchlist", not NeoDB's "wishlist". The wire word stays NeoDB's — the
    # translation lives at the federation boundary (``SHELF_STATE_TO_WIRE``), not
    # in the catalogue — so what a member stores reads the same for a film and a
    # show.
    WATCHLIST = "watchlist"
    WATCHING = "watching"
    WATCHED = "watched"
    DROPPED = "dropped"
    STATE_CHOICES = [
        (WATCHLIST, "Watchlist"),
        (WATCHING, "Watching"),
        (WATCHED, "Watched"),
        (DROPPED, "Dropped"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tv_shelves"
    )
    show = models.ForeignKey(
        TvShow,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="shelf_entries",
    )
    season = models.ForeignKey(
        TvSeason,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="shelf_entries",
    )
    episode = models.ForeignKey(
        TvEpisode,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="shelf_entries",
    )
    state = models.CharField(max_length=10, choices=STATE_CHOICES)
    rating = models.FloatField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0.0), MaxValueValidator(5.0)],
    )
    review = models.TextField(blank=True, default="", max_length=2000)
    # Federation linkage, mirroring movies.Watched: the stable note a peer
    # dereferences and the activity that carries it, so a change is an Update of
    # the same note and a removal is a Delete of it.
    fedi_review_uuid = models.UUIDField(null=True, blank=True, editable=False)
    ap_object_id = models.URLField(blank=True, default="", editable=False)
    activity = models.ForeignKey(
        "fedi.FediActivity",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        editable=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-pk"]
        constraints = [
            models.CheckConstraint(condition=_exactly_one_subject(), name="tv_shelf_one_subject"),
            models.CheckConstraint(condition=_rating_range(), name="tv_shelf_rating_range"),
            models.UniqueConstraint(
                fields=["user", "show"],
                condition=models.Q(show__isnull=False),
                name="uniq_tv_shelf_show",
            ),
            models.UniqueConstraint(
                fields=["user", "season"],
                condition=models.Q(season__isnull=False),
                name="uniq_tv_shelf_season",
            ),
            models.UniqueConstraint(
                fields=["user", "episode"],
                condition=models.Q(episode__isnull=False),
                name="uniq_tv_shelf_episode",
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.user_id}:{self.level}:{self.state}"

    def clean(self):
        self._validate_subject()


class TvWatch(SubjectMixin, models.Model):
    """One viewing of a show, season or episode by one member.

    The ``Watched`` contract at any level: a rewatch is another row, and a rating
    is per-viewing. An imported or webhook'd viewing carries the provider event
    it came from, so the same event replayed is a no-op; a viewing logged here by
    hand carries none and stays free to repeat.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tv_watches"
    )
    show = models.ForeignKey(
        TvShow, null=True, blank=True, on_delete=models.CASCADE, related_name="watches"
    )
    season = models.ForeignKey(
        TvSeason,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="watches",
    )
    episode = models.ForeignKey(
        TvEpisode,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="watches",
    )
    watched_date = models.DateTimeField()
    rating = models.FloatField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0.0), MaxValueValidator(5.0)],
    )
    review = models.TextField(blank=True, default="", max_length=2000)
    source = models.CharField(
        max_length=SOURCE_MAX_LENGTH, choices=SOURCE_CHOICES, default=SOURCE_MANUAL
    )
    # The provider's own id for this viewing event, so a replay lands on the same
    # row. Empty for a manual log, which is why the uniqueness below is partial.
    source_ref = models.CharField(max_length=255, blank=True, default="")
    # Which scheme the source numbered the viewing by, kept as provenance.
    source_numbering = models.CharField(max_length=20, blank=True, default="")
    # Federation linkage, mirroring movies.Watched (see TvShelf above).
    fedi_review_uuid = models.UUIDField(null=True, blank=True, editable=False)
    ap_object_id = models.URLField(blank=True, default="", editable=False)
    activity = models.ForeignKey(
        "fedi.FediActivity",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        editable=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-watched_date", "-pk"]
        constraints = [
            models.CheckConstraint(condition=_exactly_one_subject(), name="tv_watch_one_subject"),
            models.CheckConstraint(condition=_rating_range(), name="tv_watch_rating_range"),
            models.UniqueConstraint(
                fields=["user", "source", "source_ref"],
                condition=~models.Q(source_ref=""),
                name="uniq_tv_watch_source_ref",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "-watched_date"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.user_id}:{self.level}@{self.watched_date:%Y-%m-%d}"

    def clean(self):
        self._validate_subject()


class TvSyncJob(models.Model):
    """A resumable bulk import of a member's viewing history from one source.

    The external-sync seam, declared now and driven by no connector yet. It runs
    on Celery, never the gunicorn worker, and resumes from ``cursor`` so a large
    history imports across several runs.
    """

    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    STATE_CHOICES = [
        (PENDING, "Pending"),
        (RUNNING, "Running"),
        (DONE, "Done"),
        (FAILED, "Failed"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tv_sync_jobs"
    )
    source = models.CharField(max_length=SOURCE_MAX_LENGTH, choices=SOURCE_CHOICES)
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=PENDING)
    cursor = models.CharField(max_length=255, blank=True, default="")
    stats = models.JSONField(default=dict, blank=True)
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):  # pragma: no cover - trivial
        return f"TvSyncJob<{self.source}:{self.state}>"


class TvInboxEvent(models.Model):
    """A raw scrobble webhook, stored before it is understood.

    The inbox pattern of :class:`~fedi.models.FediInboxActivity`: keep the
    payload as it arrived, hand it to Celery, resolve it there. Declared as the
    seam; nothing consumes it yet.
    """

    RECEIVED = "received"
    PROCESSED = "processed"
    FAILED = "failed"
    STATUS_CHOICES = [
        (RECEIVED, "Received"),
        (PROCESSED, "Processed"),
        (FAILED, "Failed"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="tv_inbox_events",
    )
    source = models.CharField(max_length=SOURCE_MAX_LENGTH, choices=SOURCE_CHOICES)
    body = models.TextField()
    headers = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=RECEIVED)
    retry_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):  # pragma: no cover - trivial
        return f"TvInboxEvent<{self.source}:{self.status}>"


class TvAlias(SubjectMixin, models.Model):
    """Another address that names this subject — the TV analogue of MovieAlias.

    A catalogue numbers its own seasons, so the only durable way to know that
    its page and ours are the same season is to remember the pairing once it has
    been worked out. Without it, drawing a card would mean going and asking
    again, and a page render never leaves this server — so every mark from a
    catalogue drew a title that opened on somebody else's site.
    """

    url = models.URLField(unique=True)
    show = models.ForeignKey(
        TvShow, null=True, blank=True, on_delete=models.CASCADE, related_name="aliases"
    )
    season = models.ForeignKey(
        TvSeason, null=True, blank=True, on_delete=models.CASCADE, related_name="aliases"
    )
    episode = models.ForeignKey(
        TvEpisode, null=True, blank=True, on_delete=models.CASCADE, related_name="aliases"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["url"]
        constraints = [
            models.CheckConstraint(condition=_exactly_one_subject(), name="tv_alias_one_subject"),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"TvAlias<{self.url}>"

    def clean(self):
        self._validate_subject()


class FediRemoteTvReview(SubjectMixin, models.Model):
    """A mark a peer published about a show, season or episode.

    The TV analogue of :class:`~fedi.models.FediRemoteReview`, filed under the
    canonical subject it is about and keyed on the note's id so an edit replaces
    it (ActivityPub §6.3). Written by Phase 2 ingestion; the table exists now so
    the schema settles in one migration. Nothing federates it yet.
    """

    ap_id = models.URLField(unique=True)
    remote_actor = models.ForeignKey(
        "fedi.FediRemoteActor", on_delete=models.CASCADE, related_name="tv_reviews"
    )
    show = models.ForeignKey(
        TvShow,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="remote_reviews",
    )
    season = models.ForeignKey(
        TvSeason,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="remote_reviews",
    )
    episode = models.ForeignKey(
        TvEpisode,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="remote_reviews",
    )
    rating = models.FloatField(null=True, blank=True)
    review = models.TextField(blank=True, default="")
    # {wishlist, progress, complete, dropped} — the watchState the mark carried.
    watch_state = models.CharField(max_length=10, blank=True, default="")
    watched_date = models.DateField(null=True, blank=True)
    published = models.DateTimeField(null=True, blank=True)
    url = models.URLField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-published", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=_exactly_one_subject(), name="tv_remote_review_one_subject"
            ),
            models.CheckConstraint(condition=_rating_range(), name="tv_remote_review_rating_range"),
        ]
        indexes = [
            models.Index(fields=["show", "-published"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"RemoteTvReview<{self.ap_id}>"

    def clean(self):
        self._validate_subject()
