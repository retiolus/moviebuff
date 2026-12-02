"""Catalogue, identity and tracking for TV shows, seasons and episodes, anchored on TMDB.

Source numberings live apart from identity in :class:`TvSourceNumbering` and never reach the wire.
"""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from fedi.audience import AUDIENCES, DIRECT_AUDIENCE, known_visibility, visibility_field
from moviebuff.catalogue_language import in_language
from moviebuff.catalogues import SOURCE_CHOICES as ID_SOURCE_CHOICES
from moviebuff.catalogues import SOURCE_PEER as ID_SOURCE_PEER
from moviebuff.catalogues import provider_pattern
from moviebuff.languages import language_field

# Where a viewing came from is :func:`moviebuff.viewings.source_field`; an id's pairing is a
# different question.
from moviebuff.shelf_rows import ShelfQuerySet, ViewingManager
from moviebuff.viewing_dates import (
    NEWEST_FIRST,
    DatedViewing,
    dated_as_precise,
    precision_field,
    zone_field,
)
from moviebuff.viewings import REVIEW_KEPT, source_field
from movies.utils import tmdb_poster_url

# One source can expose several schemes (TheTVDB aired vs DVD), so the token names both.
# Only ``tmdb_aired`` is canonical; the rest are display projections that never reach the wire.
TMDB_AIRED = "tmdb_aired"
TMDB_SEASONS = "tmdb_seasons"
TVDB_AIRED = "tvdb_aired"
TVDB_DVD = "tvdb_dvd"
ABSOLUTE = "absolute"
SCENE = "scene"
ORDERING_SCHEME_CHOICES = [
    (TMDB_AIRED, "TMDB aired"),
    (TMDB_SEASONS, 'TMDB "Seasons" episode group'),
    (TVDB_AIRED, "TheTVDB aired"),
    (TVDB_DVD, "TheTVDB DVD"),
    (ABSOLUTE, "Absolute"),
    (SCENE, "Scene"),
]

# ``tmdb`` and ``tmdb_episode`` live on the rows and a DB constraint keeps them off
# :class:`TvExternalId`; they are not in NAMED_PROVIDERS. Other ids live there, Wikidata's included.
PROVIDER_TMDB = "tmdb"
PROVIDER_TMDB_EPISODE = "tmdb_episode"
PROVIDER_IMDB = "imdb"
PROVIDER_WIKIDATA = "wikidata"
PROVIDER_TVDB = "tvdb"
PROVIDER_TVDB_EPISODE = "tvdb_episode"
PROVIDER_TVMAZE = "tvmaze"
PROVIDER_TRAKT = "trakt"
PROVIDER_ALLOCINE = "allocine"
PROVIDER_ROTTEN_TOMATOES = "rottentomatoes"
PROVIDER_METACRITIC = "metacritic"
PROVIDER_MAL = "mal"
PROVIDER_ANIDB = "anidb"
PROVIDER_ANILIST = "anilist"
PROVIDER_KITSU = "kitsu"
CANONICAL_PROVIDERS = (PROVIDER_TMDB, PROVIDER_TMDB_EPISODE)
NAMED_PROVIDERS = (
    PROVIDER_IMDB,
    PROVIDER_WIKIDATA,
    PROVIDER_TVDB,
    PROVIDER_TVDB_EPISODE,
    PROVIDER_TVMAZE,
    PROVIDER_TRAKT,
    PROVIDER_ALLOCINE,
    PROVIDER_ROTTEN_TOMATOES,
    PROVIDER_METACRITIC,
    PROVIDER_MAL,
    PROVIDER_ANIDB,
    PROVIDER_ANILIST,
    PROVIDER_KITSU,
)


def _exactly_one_subject():
    """Return the check that exactly one of show/season/episode is set."""
    return (
        models.Q(show__isnull=False, season__isnull=True, episode__isnull=True)
        | models.Q(show__isnull=True, season__isnull=False, episode__isnull=True)
        | models.Q(show__isnull=True, season__isnull=True, episode__isnull=False)
    )


def _exactly_one_container():
    """Return the check that exactly one of show/season is set.

    An episode is atomic: an intention or a progress has nothing to say about one.
    """
    return models.Q(show__isnull=False, season__isnull=True) | models.Q(
        show__isnull=True, season__isnull=False
    )


def _rating_range():
    """Return the check that a rating, when given, sits within 0–5."""
    return models.Q(rating__isnull=True) | models.Q(rating__gte=0.0, rating__lte=5.0)


class SubjectMixin:
    """Shared behaviour for a row that names exactly one show, season or episode.

    Two users name a container only and have no episode column: reads use :func:`getattr` for it.
    """

    @property
    def subject(self):
        """Return the show, season or episode this row is about, or ``None``."""
        return getattr(self, "episode", None) or self.season or self.show

    @property
    def level(self):
        """Return ``"show"``, ``"season"``, ``"episode"`` or ``None``."""
        if getattr(self, "episode_id", None) is not None:
            return "episode"
        if self.season_id is not None:
            return "season"
        if self.show_id is not None:
            return "show"
        return None

    def _validate_subject(self):
        chosen = [self.show_id, self.season_id, getattr(self, "episode_id", None)]
        if sum(fk is not None for fk in chosen) != 1:
            raise ValidationError("Exactly one of show, season or episode must be set.")


class TvShow(models.Model):
    """A series, anchored on TMDB the way :class:`~movies.models.Movie` is."""

    tmdb_id = models.IntegerField(null=True, blank=True, unique=True)
    title = models.CharField(max_length=255, blank=True, default="")
    original_title = models.CharField(max_length=255, blank=True, default="")
    overview = models.TextField(blank=True, default="")
    # Title and summary per language; see ``Movie.translations``.
    translations = models.JSONField(null=True, blank=True, default=None)
    first_air_date = models.DateField(null=True, blank=True)
    # What TMDB says is coming: a returning show has a next episode before its season is opened
    # here.
    next_air_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=40, blank=True, default="")
    episode_runtime = models.PositiveIntegerField(null=True, blank=True)
    original_language = models.CharField(max_length=20, blank=True, default="")
    production_countries = models.JSONField(default=list, blank=True)
    networks = models.JSONField(default=list, blank=True)
    genres = models.JSONField(default=list, blank=True)
    tmdb_poster_path = models.TextField(blank=True, default="")
    tmdb_vote_average = models.FloatField(null=True, blank=True)
    tmdb_vote_count = models.IntegerField(null=True, blank=True)
    # Per country, as for a film; distinct from the network in ``networks`` above.
    watch_providers = models.JSONField(default=dict, blank=True)
    # Its own column: ``updated_at`` is ``auto_now``, so any save would reset it.
    calendar_checked_at = models.DateTimeField(null=True, blank=True)
    # Empty until first asked; a month on once answered, or once a too-recently edited item has
    # settled.
    wikidata_due_at = models.DateTimeField(null=True, blank=True)
    # A flag, not a separate type: NeoDB folds anime into a TV season.
    is_anime = models.BooleanField(default=False)
    # The kinds of sensitive title TMDB files it under (``moviebuff.sensitive``); null until asked.
    sensitive_categories = models.JSONField(null=True, blank=True)
    # The scheme canonical episode numbers are recorded in, almost always TMDB aired; a member's
    # display projection lives in a view setting and never changes it.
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
    def display_title(self):
        """The title in the reader's language, or the stored one when TMDB has none."""
        return in_language(
            self.translations,
            "title",
            self.title,
            native=(self.original_language, self.original_title),
        )

    @property
    def display_overview(self):
        """The summary in the reader's language, or the stored one when TMDB has none."""
        return in_language(self.translations, "overview", self.overview)

    @property
    def poster_url_card(self):
        # The size a poster grid draws at, matching ``Movie.poster_url_card``.
        return tmdb_poster_url(self.tmdb_poster_path, size="w342")

    @property
    def poster_url_small(self):
        return tmdb_poster_url(self.tmdb_poster_path, size="w154")


class TvSeason(models.Model):
    """A season, anchored on ``(show, season_number)``: TMDB gives it no id of its own."""

    show = models.ForeignKey(TvShow, on_delete=models.CASCADE, related_name="seasons")
    season_number = models.PositiveIntegerField()
    name = models.CharField(max_length=255, blank=True, default="")
    overview = models.TextField(blank=True, default="")
    air_date = models.DateField(null=True, blank=True)
    tmdb_poster_path = models.TextField(blank=True, default="")
    # TMDB's count, apart from catalogued rows (episodes ingest lazily): progress counts against
    # this. Zero when TMDB has not said.
    episode_count = models.PositiveIntegerField(default=0)
    # ``{"fr": {"title": …, "overview": …}}``, null until TMDB has been asked; see
    # ``TvShow.translations``.
    translations = models.JSONField(null=True, blank=True, default=None)
    # Whether the season was last read with credits: one read before they were asked for is read
    # again.
    credits_read = models.BooleanField(default=False)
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

    @property
    def display_name(self):
        """The name in the reader's language, or the stored one when TMDB has none."""
        return in_language(self.translations, "title", self.name)

    @property
    def label(self):
        """What a page calls the season: its own name, else 'Specials' or 'Season N'."""
        if self.display_name:
            return self.display_name
        if self.season_number == 0:
            return _("Specials")
        return _("Season %(number)s") % {"number": self.season_number}

    @property
    def display_overview(self):
        """The summary in the reader's language, or the stored one when TMDB has none."""
        return in_language(self.translations, "overview", self.overview)


class TvEpisode(models.Model):
    """An episode, the canonical unit a viewing is tracked against."""

    season = models.ForeignKey(TvSeason, on_delete=models.CASCADE, related_name="episodes")
    tmdb_episode_id = models.IntegerField(null=True, blank=True, unique=True)
    episode_number = models.PositiveIntegerField()
    name = models.CharField(max_length=255, blank=True, default="")
    overview = models.TextField(blank=True, default="")
    air_date = models.DateField(null=True, blank=True)
    tmdb_still_path = models.TextField(blank=True, default="")
    # ``{"fr": {"title": …, "overview": …}}``, null until TMDB has been asked; see
    # ``TvShow.translations``.
    translations = models.JSONField(null=True, blank=True, default=None)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["season", "episode_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["season", "episode_number"], name="uniq_tv_episode_per_season"
            ),
        ]
        # What a calendar asks for: the one date nothing else indexes, across a shelf of shows.
        indexes = [models.Index(fields=["air_date"], name="tv_episode_air_date")]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.season_id}:E{self.episode_number}"

    def get_absolute_url(self):
        return reverse("tv_episode", args=[self.pk])

    @property
    def display_name(self):
        """The name in the reader's language, or the stored one when TMDB has none."""
        return in_language(self.translations, "title", self.name)

    @property
    def display_overview(self):
        """The summary in the reader's language, or the stored one when TMDB has none."""
        return in_language(self.translations, "overview", self.overview)

    @property
    def show(self):
        return self.season.show


def subject_field(subject):
    """Return the field naming a catalogue object's level: show, season or episode."""
    if isinstance(subject, TvEpisode):
        return "episode"
    if isinstance(subject, TvSeason):
        return "season"
    if isinstance(subject, TvShow):
        return "show"
    raise TypeError(f"{subject!r} is not a TV subject")


def container_field(subject):
    """Return the field naming a container's level, show or season; raise on an episode."""
    if isinstance(subject, TvEpisode):
        raise TypeError(f"{subject!r} is an episode: it holds no shelf of its own")
    return subject_field(subject)


class TvExternalId(SubjectMixin, models.Model):
    """A stable id another catalogue gives this show, season or episode.

    Recording a pairing once lets it resolve without asking again; scrobble ids live here too.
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
    provider = models.CharField(
        max_length=20,
        validators=[RegexValidator(provider_pattern(NAMED_PROVIDERS))],
    )
    value = models.CharField(max_length=255)
    # Who paired the id settles a disagreement (:func:`moviebuff.catalogues.outranks`); weakest by
    # default.
    source = models.CharField(max_length=20, choices=ID_SOURCE_CHOICES, default=ID_SOURCE_PEER)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["provider", "value"]
        constraints = [
            models.CheckConstraint(
                condition=_exactly_one_subject(), name="tv_external_id_one_subject"
            ),
            # An id names one thing: the same (provider, value) against a second subject is refused.
            models.UniqueConstraint(fields=["provider", "value"], name="uniq_tv_external_id"),
            # The canonical anchors live on the rows: keeps identity single-homed.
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
    """One source's numbering of a canonical episode.

    TheTVDB S11E3 may be TMDB S10E1. Never reaches the wire; tracking uses the canonical row.
    """

    episode = models.ForeignKey(
        TvEpisode, on_delete=models.CASCADE, related_name="source_numberings"
    )
    ordering_scheme = models.CharField(max_length=20, choices=ORDERING_SCHEME_CHOICES)
    season_number = models.PositiveIntegerField(null=True, blank=True)
    episode_number = models.PositiveIntegerField(null=True, blank=True)
    absolute_number = models.PositiveIntegerField(null=True, blank=True)
    # A source may sit a fixed distance from canonical (TheTVDB's +1 day, an absolute offset).
    # Projects only, never matches: it cannot pull a scrobble onto a neighbour.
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
            # How a positional last-resort resolve reads it.
            models.Index(fields=["ordering_scheme", "season_number", "episode_number"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.episode_id}:{self.ordering_scheme}"


class TvWatchlist(SubjectMixin, models.Model):
    """A show or a season a member means to watch: an intention, nothing more.

    A row taken off the list is kept with ``removed_at``: its note is still read.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tv_watchlist"
    )
    show = models.ForeignKey(
        TvShow,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="watchlist_entries",
    )
    season = models.ForeignKey(
        TvSeason,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="watchlist_entries",
    )
    added_date = models.DateTimeField(auto_now_add=True)
    # Null while still on the list.
    removed_at = models.DateTimeField(null=True, blank=True)
    # Federation linkage, as movies.Watchlist and TvWatch.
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
    visibility = visibility_field()
    source = source_field()

    objects = ShelfQuerySet.as_manager()

    class Meta:
        ordering = ["-added_date", "-pk"]
        constraints = [
            known_visibility("tv_watchlist"),
            models.CheckConstraint(
                condition=_exactly_one_container(), name="tv_watchlist_one_container"
            ),
            models.UniqueConstraint(
                fields=["user", "show"],
                condition=models.Q(show__isnull=False, removed_at__isnull=True),
                name="uniq_tv_watchlist_show",
            ),
            models.UniqueConstraint(
                fields=["user", "season"],
                condition=models.Q(season__isnull=False, removed_at__isnull=True),
                name="uniq_tv_watchlist_season",
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.user_id}:{self.level}:watchlist"

    def clean(self):
        self._validate_subject()


class TvProgress(SubjectMixin, models.Model):
    """How far a member has got through a show or a season: a fact, kept in one column.

    Derived by :func:`tv.services.progress.recompute_progress`; a count outranks a typed word.
    """

    WATCHING = "watching"
    WATCHED = "watched"
    DROPPED = "dropped"
    STATE_CHOICES = [
        (WATCHING, "Watching"),
        (WATCHED, "Watched"),
        (DROPPED, "Dropped"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tv_progress"
    )
    show = models.ForeignKey(
        TvShow,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="progress_entries",
    )
    season = models.ForeignKey(
        TvSeason,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="progress_entries",
    )
    state = models.CharField(max_length=10, choices=STATE_CHOICES)
    # Whether a count wrote this or a member did: a hand-written row is left alone until an episode
    # moves.
    derived = models.BooleanField(default=False)
    # Only set on a row the member typed: a counted standing is nobody's gesture and just goes.
    removed_at = models.DateTimeField(null=True, blank=True)
    # A derived standing never publishes: the viewing that got there is the statement.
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
    visibility = visibility_field()
    source = source_field()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ShelfQuerySet.as_manager()

    class Meta:
        ordering = ["-updated_at", "-pk"]
        constraints = [
            known_visibility("tv_progress"),
            models.CheckConstraint(
                condition=_exactly_one_container(), name="tv_progress_one_container"
            ),
            models.UniqueConstraint(
                fields=["user", "show"],
                condition=models.Q(show__isnull=False, removed_at__isnull=True),
                name="uniq_tv_progress_show",
            ),
            models.UniqueConstraint(
                fields=["user", "season"],
                condition=models.Q(season__isnull=False, removed_at__isnull=True),
                name="uniq_tv_progress_season",
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.user_id}:{self.level}:{self.state}"

    def clean(self):
        self._validate_subject()


class TvWatch(DatedViewing, SubjectMixin, models.Model):
    """One viewing of a show, season or episode by one member.

    A rewatch is another row. A replayed provider event is a no-op; a manual log carries none.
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
    # Null when the member does not remember; see :mod:`moviebuff.viewing_dates`.
    watched_date = models.DateTimeField(null=True, blank=True)
    watched_precision = precision_field()
    watched_zone = zone_field()
    rating = models.FloatField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0.0), MaxValueValidator(5.0)],
    )
    review = models.TextField(blank=True, default="", max_length=REVIEW_KEPT)
    # The review gives the episode away: it travels as a content warning and folds for every reader
    # but the author.
    spoiler = models.BooleanField(default=False)
    # The language ``review`` is written in; empty without one, or when nobody said.
    language = language_field()
    # When the member gave the grade this viewing holds; see :func:`moviebuff.viewings.graded_at`.
    graded_at = models.DateTimeField(null=True, blank=True, editable=False)
    source = source_field()
    # The provider's id for this event, so a replay lands on the same row. Empty for a manual log
    # (partial uniqueness).
    source_ref = models.CharField(max_length=255, blank=True, default="")
    # The scheme the source numbered the viewing by.
    source_numbering = models.CharField(max_length=20, blank=True, default="")
    # The run this tick belongs to, when ticked one at a time; the run's note speaks for it, a
    # graded or reviewed tick leaves.
    session = models.ForeignKey(
        "tv.TvWatchSession",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ticks",
        editable=False,
    )
    # The viewing that swept this tick in, when written by marking the season or series above.
    # Recorded, not inferred from a shared date: a season finished later is redated.
    swept_by = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="swept",
        editable=False,
    )
    # Federation linkage, as movies.Watched.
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
    visibility = visibility_field()
    created_at = models.DateTimeField(auto_now_add=True)
    # Null while it counts. Kept rather than destroyed: the published note is still read, and the
    # history shows it.
    removed_at = models.DateTimeField(null=True, blank=True)

    # Forgetting is the default here; see ViewingManager.
    objects = ViewingManager()
    all_viewings = ShelfQuerySet.as_manager()

    class Meta:
        ordering = NEWEST_FIRST
        constraints = [
            known_visibility("tv_watch"),
            dated_as_precise("tv_watch"),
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
        return f"{self.user_id}:{self.level}@{self.watched_date or '?'}"

    def clean(self):
        self._validate_subject()


class TvWatchRemoval(DatedViewing, SubjectMixin, models.Model):
    """A viewing of a series, a season or an episode the member took back.

    Counterpart of :class:`movies.models.WatchedRemoval`: the source must find it taken back.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tv_watch_removals"
    )
    show = models.ForeignKey(
        TvShow, null=True, blank=True, on_delete=models.CASCADE, related_name="removals"
    )
    season = models.ForeignKey(
        TvSeason, null=True, blank=True, on_delete=models.CASCADE, related_name="removals"
    )
    episode = models.ForeignKey(
        TvEpisode, null=True, blank=True, on_delete=models.CASCADE, related_name="removals"
    )
    watched_date = models.DateTimeField(null=True, blank=True)
    watched_precision = precision_field()
    watched_zone = zone_field()
    source = source_field()
    removed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-removed_at", "-pk"]
        constraints = [
            dated_as_precise("tv_watch_removal"),
            models.CheckConstraint(
                condition=_exactly_one_subject(), name="tv_watch_removal_one_subject"
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.user_id}:{self.level}:taken back"


class TvWatchSession(SubjectMixin, models.Model):
    """A run of episodes a member ticked off in one sitting, and the note it raised.

    Later ticks inside a window rewrite the note in place; only bare ticks join.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tv_watch_sessions"
    )
    # The series the window is scoped to: two series in one evening are two runs, and ``subject``
    # moves.
    series = models.ForeignKey(TvShow, on_delete=models.CASCADE, related_name="watch_sessions")
    # The nearest thing holding all of the run.
    show = models.ForeignKey(
        TvShow, null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    season = models.ForeignKey(
        TvSeason, null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    episode = models.ForeignKey(
        TvEpisode, null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    opened_at = models.DateTimeField(auto_now_add=True)
    # Stored rather than read off the newest tick: a deleted tick must not reopen a run.
    last_tick_at = models.DateTimeField()
    # Null while still taking ticks. Written by the next tick to arrive, not by a clock; the
    # constraint below leans on it so only one run per member and series is open.
    closed_at = models.DateTimeField(null=True, blank=True)
    # Federation linkage, as every note-bearing row.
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
    visibility = visibility_field()

    class Meta:
        ordering = ["-last_tick_at", "-pk"]
        constraints = [
            known_visibility("tv_watch_session"),
            models.CheckConstraint(
                condition=_exactly_one_subject(), name="tv_watch_session_one_subject"
            ),
            # One run per evening, enforced by the database: a media server marking a season played
            # sends an event per episode in the same second, and two workers could each open a run.
            models.UniqueConstraint(
                fields=["user", "series"],
                condition=models.Q(closed_at__isnull=True),
                name="uniq_tv_watch_session_open",
            ),
        ]
        indexes = [
            # How a tick finds its run: this member, this series, most recently touched first.
            models.Index(fields=["user", "series", "-last_tick_at"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.user_id}:{self.series_id}@{self.last_tick_at:%Y-%m-%d %H:%M}"

    def clean(self):
        self._validate_subject()


class TvAlias(SubjectMixin, models.Model):
    """Another address that names this subject, the TV analogue of MovieAlias.

    Remembering the pairing keeps a page render from leaving this server.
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
    """An entry a peer published about a show, season or episode.

    Filed under the canonical subject, keyed on the note id so an edit replaces it.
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
    language = language_field()
    # The warning its author put over the note (``summary``), as plain text; the words fold behind
    # it.
    warning = models.TextField(blank=True, default="", db_default="")
    # {wishlist, progress, complete, dropped}: the watchState the entry carried.
    watch_state = models.CharField(max_length=10, blank=True, default="")
    # The same words about the series (``tv.stands``): an episode's own ``watchState`` is
    # "complete" whatever the series is doing. Empty on an entry about the series itself.
    stands = models.CharField(max_length=10, blank=True, default="")
    watched_date = models.DateField(null=True, blank=True)
    published = models.DateTimeField(null=True, blank=True)
    url = models.URLField(blank=True)
    # Who the note was written for (:mod:`fedi.audience`); only a public one is shown or averaged.
    audience = models.CharField(
        max_length=10,
        choices=[(value, value) for value in AUDIENCES],
        default=DIRECT_AUDIENCE,
        db_default=DIRECT_AUDIENCE,
    )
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
