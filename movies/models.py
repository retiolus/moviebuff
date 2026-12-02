from urllib.parse import urlparse

from django.contrib.auth.models import User
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.urls import reverse
from django.utils import timezone

from fedi.audience import known_visibility, visibility_field
from fedi.models import FediActivity
from moviebuff.catalogue_language import in_language
from moviebuff.catalogues import SOURCE_CHOICES as ID_SOURCE_CHOICES
from moviebuff.catalogues import SOURCE_PEER as ID_SOURCE_PEER
from moviebuff.catalogues import provider_pattern
from moviebuff.facts import language_name
from moviebuff.languages import language_field
from moviebuff.shelf_rows import ShelfQuerySet, ViewingManager
from moviebuff.viewing_dates import (
    NEWEST_FIRST,
    DatedViewing,
    dated_as_precise,
    precision_field,
    zone_field,
)
from moviebuff.viewings import REVIEW_KEPT, source_field

from .utils import tmdb_poster_url

# ``tmdb`` and ``imdb`` are anchors on the row, never on :class:`MovieExternalId` (a constraint).
# Every other id lives there, Wikidata's under its property number (:mod:`moviebuff.wikidata_ids`).
PROVIDER_TMDB = "tmdb"
PROVIDER_IMDB = "imdb"
PROVIDER_WIKIDATA = "wikidata"
PROVIDER_TVDB = "tvdb"
PROVIDER_TRAKT = "trakt"
PROVIDER_LETTERBOXD = "letterboxd"
PROVIDER_DOUBAN = "douban"
PROVIDER_BANGUMI = "bangumi"
PROVIDER_ALLOCINE = "allocine"
PROVIDER_ROTTEN_TOMATOES = "rottentomatoes"
PROVIDER_METACRITIC = "metacritic"
PROVIDER_MAL = "mal"
PROVIDER_ANIDB = "anidb"
PROVIDER_ANILIST = "anilist"
PROVIDER_KITSU = "kitsu"
CANONICAL_PROVIDERS = (PROVIDER_TMDB, PROVIDER_IMDB)
NAMED_PROVIDERS = (
    PROVIDER_WIKIDATA,
    PROVIDER_TVDB,
    PROVIDER_TRAKT,
    PROVIDER_LETTERBOXD,
    PROVIDER_DOUBAN,
    PROVIDER_BANGUMI,
    PROVIDER_ALLOCINE,
    PROVIDER_ROTTEN_TOMATOES,
    PROVIDER_METACRITIC,
    PROVIDER_MAL,
    PROVIDER_ANIDB,
    PROVIDER_ANILIST,
    PROVIDER_KITSU,
)


class Movie(models.Model):
    tmdb_id = models.IntegerField(null=True, blank=True, unique=True)
    title = models.CharField(max_length=255)
    original_title = models.CharField(max_length=255, blank=True, default="")
    overview = models.TextField()
    release_date = models.DateField(null=True, blank=True)
    # TMDB dates a film per country and kind; these are the earliest of their kind anywhere.
    digital_release_date = models.DateField(null=True, blank=True)
    physical_release_date = models.DateField(null=True, blank=True)
    # The earliest release of any kind anywhere, a premiere or a festival included.
    first_shown_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=40, blank=True, default="")
    original_language = models.TextField(blank=True, default="")
    budget = models.TextField(blank=True, default="")
    revenue = models.BigIntegerField(null=True, blank=True)
    runtime = models.TextField(blank=True, default="")
    # Kept as TMDB hands them over: names to read, never keys to join on.
    production_countries = models.JSONField(default=list, blank=True)
    studios = models.JSONField(default=list, blank=True)
    # TMDB's own names; a shelf narrows by matching one against a list drawn from the shelf itself.
    genres = models.JSONField(default=list, blank=True)
    tmdb_poster_path = models.TextField()
    tmdb_vote_average = models.FloatField(null=True, blank=True)
    tmdb_vote_count = models.IntegerField(null=True, blank=True)
    # The kinds of sensitive title TMDB files it under (``moviebuff.sensitive``); null until asked.
    sensitive_categories = models.JSONField(null=True, blank=True)
    imdb_id = models.TextField(blank=True, default="")
    # Per country, e.g. {"FR": ["Netflix", "Max"]}: names to read, only for countries somebody reads
    # in.
    watch_providers = models.JSONField(default=dict, blank=True)
    # When the calendar last asked TMDB about this film's dates; apart from ``last_updated``, which
    # the page's own question uses.
    calendar_checked_at = models.DateTimeField(null=True, blank=True)
    # When Wikidata is next asked: empty until first, a month on once answered.
    wikidata_due_at = models.DateTimeField(null=True, blank=True)
    last_updated = models.IntegerField(null=True, blank=True)
    # ``{"fr": {"title": …, "overview": …}}``; ``title`` and ``overview`` stay TMDB's English, which
    # travels to other servers. Null until TMDB was asked; ``{}`` when it had none.
    translations = models.JSONField(null=True, blank=True, default=None)

    def __str__(self):
        year = self.release_date.year if self.release_date else None
        return f"{self.title} ({year})" if year else self.title

    def get_absolute_url(self):
        return reverse("movie_details", args=[self.pk])

    @property
    def display_title(self):
        return in_language(
            self.translations,
            "title",
            self.title,
            native=(self.original_language, self.original_title),
        )

    @property
    def display_overview(self):
        return in_language(self.translations, "overview", self.overview)

    @property
    def poster_path(self):
        if not self.tmdb_poster_path:
            return ""
        path = self.tmdb_poster_path
        if path.startswith("http://") or path.startswith("https://"):
            path = urlparse(path).path
        if "/" in path:
            path = "/" + path.split("/")[-1]
        if not path.startswith("/"):
            path = "/" + path
        return path

    @property
    def runtime_minutes(self):
        """How long the film runs, or ``None`` (TMDB sends ``0`` for no length)."""
        try:
            minutes = int(self.runtime)
        except (TypeError, ValueError):
            return None
        return minutes or None

    @property
    def original_language_name(self):
        return language_name(self.original_language)

    @property
    def poster_url_small(self):
        return tmdb_poster_url(self.poster_path, size="w154")

    @property
    def poster_url_card(self):
        return tmdb_poster_url(self.poster_path, size="w342")

    @property
    def poster_url_large(self):
        return tmdb_poster_url(self.poster_path, size="w500")


class CatalogueSettings(models.Model):
    """What of TMDB's catalogue this server shows, as the moderators set it: one row, or none."""

    # How each kind of sensitive title is treated, by ``moviebuff.sensitive.Category``; the
    # defaults stand for any kind left out.
    sensitive_titles = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(pk=1), name="movies_catalogue_settings_is_one"
            ),
        ]

    def __str__(self) -> str:
        return "Catalogue settings"


class MovieRelease(models.Model):
    """The day a film reached one country, one kind of release at a time.

    Unlike the three dates on :class:`Movie` (earliest anywhere): only for ``served_countries``.
    """

    CINEMA = "cinema"
    DIGITAL = "digital"
    PHYSICAL = "physical"
    KIND_CHOICES = [
        (CINEMA, "Cinema"),
        (DIGITAL, "Digital"),
        (PHYSICAL, "Physical"),
    ]

    movie = models.ForeignKey(Movie, on_delete=models.CASCADE, related_name="releases")
    country = models.CharField(max_length=2)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    day = models.DateField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["day", "movie", "kind"]
        constraints = [
            models.UniqueConstraint(
                fields=["movie", "country", "kind"],
                name="uniq_movie_release_per_country_kind",
            ),
        ]
        indexes = [models.Index(fields=["country", "day"], name="movie_release_country_day")]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.movie_id} {self.kind} {self.country} {self.day}"


class MovieAlias(models.Model):
    """Another address that names this movie.

    A peer numbers its catalogue its own way: the remembered pairing says two pages are one movie.
    """

    movie = models.ForeignKey(Movie, on_delete=models.CASCADE, related_name="aliases")
    url = models.URLField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["url"]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.url


class MovieExternalId(models.Model):
    """A stable id another catalogue gives this film (as :class:`~tv.models.TvExternalId`).

    Unlike :class:`MovieAlias` (a peer's address), every server reads it on its own.
    """

    movie = models.ForeignKey(Movie, on_delete=models.CASCADE, related_name="external_ids")
    provider = models.CharField(
        max_length=20,
        validators=[RegexValidator(provider_pattern(NAMED_PROVIDERS))],
    )
    value = models.CharField(max_length=255)
    # Who paired the id, which settles a disagreement (:func:`moviebuff.catalogues.outranks`);
    # weakest by default.
    source = models.CharField(max_length=20, choices=ID_SOURCE_CHOICES, default=ID_SOURCE_PEER)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["provider", "value"]
        constraints = [
            # An id names one thing: filing it against a second film is refused.
            models.UniqueConstraint(fields=["provider", "value"], name="uniq_movie_external_id"),
            # The canonical anchors live on the row: keeps identity single-homed.
            models.CheckConstraint(
                condition=~models.Q(provider__in=CANONICAL_PROVIDERS),
                name="movie_external_id_no_canonical_anchor",
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.provider}:{self.value}"


class Watched(DatedViewing, models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    movie = models.ForeignKey(Movie, on_delete=models.CASCADE)
    watched_date = models.DateTimeField(null=True, blank=True)
    watched_precision = precision_field()
    watched_zone = zone_field()
    rating = models.FloatField(
        validators=[MinValueValidator(0.0), MaxValueValidator(5.0)], null=True, blank=True
    )
    review = models.TextField(max_length=REVIEW_KEPT, blank=True)
    # The review gives the film away: travels as a content warning, folded here for every reader but
    # the author.
    spoiler = models.BooleanField(default=False, db_default=False)
    # The language ``review`` is written in; empty without one, or when nobody said.
    language = language_field()
    # When the member gave the grade this viewing holds; see :func:`moviebuff.viewings.graded_at`.
    graded_at = models.DateTimeField(null=True, blank=True, editable=False)
    # An imported viewing carries the far side's reference: the same file read twice lands on one
    # row. Logged here carries none, so the uniqueness is partial and a rewatch stays free.
    source = source_field()
    source_ref = models.CharField(max_length=255, blank=True, default="")
    fedi_review_uuid = models.UUIDField(null=True, blank=True, editable=False)
    ap_object_id = models.URLField(blank=True, default="", editable=False)
    activity = models.ForeignKey(
        FediActivity,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="watched_entries",
        editable=False,
    )
    # Who may read this viewing, its grade and its words; the published note is addressed the same.
    visibility = visibility_field()
    # When the row was written, as against ``watched_date``; the correction window runs from it.
    # Null on older rows, which fall back to the day watched.
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    # When the member took this viewing back, or null while it counts; kept as every shelf row is
    # (:mod:`moviebuff.shelf_rows`).
    removed_at = models.DateTimeField(null=True, blank=True)

    objects = ViewingManager()
    all_viewings = ShelfQuerySet.as_manager()

    class Meta:
        ordering = NEWEST_FIRST
        constraints = [
            models.UniqueConstraint(
                fields=["user", "source", "source_ref"],
                condition=~models.Q(source_ref=""),
                name="uniq_watched_source_ref",
            ),
            known_visibility("watched"),
            dated_as_precise("watched"),
        ]

    def __str__(self):
        return f"{self.user} · {self.movie}"


class Watchlist(models.Model):
    """A film a member means to watch: the intention axis, as a series has one.

    A row taken back is marked and kept: see :class:`moviebuff.shelf_rows.ShelfQuerySet`.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    movie = models.ForeignKey(Movie, on_delete=models.CASCADE)
    added_date = models.DateTimeField(auto_now_add=True)
    removed_at = models.DateTimeField(null=True, blank=True)
    # The note this addition was published as; older rows carry none and the history offers nothing
    # to open.
    ap_object_id = models.URLField(blank=True, default="", editable=False)
    visibility = visibility_field()
    source = source_field()

    objects = ShelfQuerySet.as_manager()

    class Meta:
        constraints = [
            known_visibility("watchlist"),
            models.UniqueConstraint(
                fields=["user", "movie"],
                condition=models.Q(removed_at__isnull=True),
                name="uniq_watchlist_live",
            ),
        ]

    def __str__(self):
        return f"{self.user} · {self.movie}"


class WatchedRemoval(DatedViewing, models.Model):
    """A viewing of a film the member took back: which film, which day, from where.

    Apart from :class:`Watched`: a source that sent it must find it was taken back.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="watched_removals")
    movie = models.ForeignKey(Movie, on_delete=models.CASCADE, related_name="removals")
    watched_date = models.DateTimeField(null=True, blank=True)
    watched_precision = precision_field()
    watched_zone = zone_field()
    source = source_field()
    removed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-removed_at", "-pk"]
        constraints = [dated_as_precise("watched_removal")]

    def __str__(self):
        return f"{self.user} · {self.movie} (taken back)"
