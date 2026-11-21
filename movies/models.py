from urllib.parse import urlparse

from django.contrib.auth.models import User
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.urls import reverse
from django.utils import timezone

from fedi.audience import known_visibility, visibility_field
from fedi.models import FediActivity

# Two questions with the same word for an answer: where the pairing of an *id*
# came from, and where a *viewing* came from. Aliased apart here so neither can
# be read for the other — the tv app spells the distinction the same way.
from moviebuff.catalogue_language import in_language
from moviebuff.catalogues import SOURCE_CHOICES as ID_SOURCE_CHOICES
from moviebuff.catalogues import SOURCE_PEER as ID_SOURCE_PEER
from moviebuff.catalogues import provider_pattern
from moviebuff.facts import language_name
from moviebuff.shelf_rows import ShelfQuerySet, ViewingManager
from moviebuff.viewing_dates import NEWEST_FIRST, dated_as_precise, precision_field
from moviebuff.viewings import source_field

from .utils import tmdb_poster_url

# Where a film is catalogued outside this server. ``tmdb`` and ``imdb`` are the
# canonical anchors: they live on the row itself (``Movie.tmdb_id``,
# ``Movie.imdb_id``), and identity stays single-homed only if they never also
# appear on :class:`MovieExternalId`. They are kept as constants — the resolver
# routes them to the row anchors — but they are NOT in ``NAMED_PROVIDERS``, and
# a constraint forbids them on the secondary table. Every other id is a
# secondary one held there. The set mirrors :mod:`tv.models` minus the ones only
# a series has, plus the ones only a film has.
#
# Beside the named ones, the table holds every other identifier Wikidata gives
# the film, under the number of the property stating it (``P2603``): none of them
# has an address this server can write, so none travels, but any of them names
# the film here — see :mod:`moviebuff.wikidata_ids`.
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
    # Unique since the initial schema, lost in 0005 on the way to nullable, and
    # restored in 0021 — nothing ever meant a TMDB id to name two films.
    tmdb_id = models.IntegerField(null=True, blank=True, unique=True)
    title = models.CharField(max_length=255)
    original_title = models.CharField(max_length=255, blank=True, default="")
    overview = models.TextField()
    release_date = models.DateField(null=True, blank=True)
    # TMDB dates a film once per country and per kind of release. Theatrical is
    # the primary date above; these two are the earliest of their kind anywhere,
    # which is the honest answer to "when could I watch it at home".
    digital_release_date = models.DateField(null=True, blank=True)
    physical_release_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=40, blank=True, default="")
    original_language = models.TextField(blank=True, default="")
    budget = models.TextField(blank=True, default="")
    revenue = models.BigIntegerField(null=True, blank=True)
    runtime = models.TextField(blank=True, default="")
    # [{"code": "GB", "name": "United Kingdom"}] and ["Universal Pictures", …],
    # kept as TMDB hands them over: names to read, never keys to join on.
    production_countries = models.JSONField(default=list, blank=True)
    studios = models.JSONField(default=list, blank=True)
    # ["Crime", "Drama"], TMDB's own names. A shelf narrows by these, and it
    # narrows by matching one of them against a list drawn from the shelf
    # itself, so what matters is that a genre is spelled the same everywhere —
    # not that it be a row somewhere with an identifier of its own.
    genres = models.JSONField(default=list, blank=True)
    tmdb_poster_path = models.TextField()
    tmdb_vote_average = models.FloatField(null=True, blank=True)
    tmdb_vote_count = models.IntegerField(null=True, blank=True)
    imdb_id = models.TextField(blank=True, default="")
    # Where a subscription carries it, per country: {"FR": ["Netflix", "Max"]}.
    # Kept the way ``studios`` is — names to read, never keys to join on — and
    # only for the countries somebody here reads in.
    watch_providers = models.JSONField(default=dict, blank=True)
    # When the calendar last asked TMDB about this film's dates. A column of its
    # own rather than ``last_updated``, which answers the different question the
    # film's own page asks; one must not silence the other.
    calendar_checked_at = models.DateTimeField(null=True, blank=True)
    # When Wikidata is next to be asked which identifiers this film carries:
    # empty until it first is, a month on once it has answered, and the moment
    # an item edited too recently to be kept will have stood long enough.
    wikidata_due_at = models.DateTimeField(null=True, blank=True)
    last_updated = models.IntegerField(null=True, blank=True)
    # Title and summary in each language the site speaks, as TMDB translates
    # them: ``{"fr": {"title": …, "overview": …}}``. ``title`` and ``overview``
    # stay what TMDB gives in English, and are what travels to other servers;
    # a page reads :attr:`display_title` and :attr:`display_overview`. Null
    # until TMDB has been asked; ``{}`` when it was and had none to give.
    translations = models.JSONField(null=True, blank=True, default=None)

    def __str__(self):
        year = self.release_date.year if self.release_date else None
        return f"{self.title} ({year})" if year else self.title

    def get_absolute_url(self):
        return reverse("movie_details", args=[self.pk])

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
        """How long the film runs, or ``None`` when nobody knows.

        TMDB hands its runtime over as a number and sends ``0`` for a film it
        has no length for, which is not a film that lasts no time.
        """
        try:
            minutes = int(self.runtime)
        except (TypeError, ValueError):
            return None
        return minutes or None

    @property
    def original_language_name(self):
        """Return the readable language name, falling back to the raw TMDB code."""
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


class MovieRelease(models.Model):
    """The day a film reached one country, one kind of release at a time.

    The three dates on :class:`Movie` answer "when could I see this at all,
    anywhere", which is the only answer a page with no idea where its reader
    sits can give. This answers the other question — when it opens *here* — and
    the two are kept apart rather than one being made to stand for the other.

    Rows exist only for the countries this server has readers in; see
    :func:`moviebuff.countries.served_countries`.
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
        # What a calendar asks for: a window of days, narrowed to one country.
        indexes = [models.Index(fields=["country", "day"], name="movie_release_country_day")]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.movie_id} {self.kind} {self.country} {self.day}"


class MovieAlias(models.Model):
    """Another address that names this movie.

    A peer numbers its catalogue its own way, so the only durable way to know
    that its movie page and ours are the same movie is to remember the pairing
    once it has been established. Peers publish the addresses they already know
    alongside their own, so following those turns pairwise agreements into one
    shared identity across the servers that have met.
    """

    movie = models.ForeignKey(Movie, on_delete=models.CASCADE, related_name="aliases")
    url = models.URLField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["url"]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.url


class MovieExternalId(models.Model):
    """A stable id another catalogue gives this film.

    What :class:`~tv.models.TvExternalId` is for a series, under the same rule:
    two catalogues agree only on an identifier neither of them owns, so recording
    a pairing once is what lets it resolve without asking again.

    Distinct from :class:`MovieAlias`, which pairs the film with a peer's
    *address* — a fact about one server, true only for as long as that server
    answers there. This pairs it with a catalogue number every server can read
    on its own, which is what an id arriving from outside the Fediverse carries.
    """

    movie = models.ForeignKey(Movie, on_delete=models.CASCADE, related_name="external_ids")
    provider = models.CharField(
        max_length=20,
        validators=[RegexValidator(provider_pattern(NAMED_PROVIDERS))],
    )
    value = models.CharField(max_length=255)
    # Who paired the id with this film, which is what settles a disagreement —
    # see :func:`moviebuff.catalogues.outranks`. Weakest by default, so a writer
    # that does not say where it got a pairing cannot pin it down for good.
    source = models.CharField(max_length=20, choices=ID_SOURCE_CHOICES, default=ID_SOURCE_PEER)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["provider", "value"]
        constraints = [
            # An id names one thing: filing the same (provider, value) against a
            # second film is refused, which is what makes resolution certain.
            models.UniqueConstraint(fields=["provider", "value"], name="uniq_movie_external_id"),
            # The canonical anchors live on the row; keeping them off the
            # secondary table is what makes identity single-homed.
            models.CheckConstraint(
                condition=~models.Q(provider__in=CANONICAL_PROVIDERS),
                name="movie_external_id_no_canonical_anchor",
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.provider}:{self.value}"


class Watched(models.Model):
    """One viewing of a movie by one member. A rewatch is another row."""

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    movie = models.ForeignKey(Movie, on_delete=models.CASCADE)
    # Null when the member does not remember; see :mod:`moviebuff.viewing_dates`.
    watched_date = models.DateTimeField(null=True, blank=True)
    watched_precision = precision_field()
    rating = models.FloatField(
        validators=[MinValueValidator(0.0), MaxValueValidator(5.0)], null=True, blank=True
    )
    review = models.TextField(max_length=500, blank=True)
    # The author saying the review gives the film away. It travels as a content
    # warning, and folds the words here for every reader but them.
    spoiler = models.BooleanField(default=False, db_default=False)
    # Where this viewing came from, on the terms :class:`~tv.models.TvWatch`
    # already had: an imported or scrobbled viewing carries the reference the
    # far side names it by, so the same file read twice lands on the same row
    # instead of doubling a member's diary. A viewing logged here carries none,
    # which is why the uniqueness below is partial and a rewatch stays free to
    # repeat.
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
    # Who may read this viewing, its grade and its words — see
    # :class:`fedi.audience.Visibility`. The note it publishes is addressed the
    # same way, and every page that shows it to somebody else asks it first.
    visibility = visibility_field()
    # When the row was written, which is when its statement was made — as opposed
    # to watched_date, which is when the film was seen and may be years earlier.
    # The correction window runs from this one. Null on rows written before the
    # column existed, which fall back to the day watched and so read as history.
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    # When the member took this viewing back, or null while it counts. Kept rather
    # than destroyed for the reason every shelf row is: the note it published is
    # still being read. See :mod:`moviebuff.shelf_rows`.
    removed_at = models.DateTimeField(null=True, blank=True)

    # Forgetting is the default here — see ViewingManager for why.
    objects = ViewingManager()
    all_viewings = ShelfQuerySet.as_manager()

    class Meta:
        # Two viewings can share a day, so the id breaks the tie.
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
    """A film a member means to watch — the intention axis, as a series has one.

    A row taken back is marked and kept rather than destroyed; the rule and the
    reason are :class:`moviebuff.shelf_rows.ShelfQuerySet`'s, and the series'
    shelves obey the same one.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    movie = models.ForeignKey(Movie, on_delete=models.CASCADE)
    added_date = models.DateTimeField(auto_now_add=True)
    # When the member took it back off, or null while it is still on the list.
    removed_at = models.DateTimeField(null=True, blank=True)
    # The note this addition was published as, remembered the way
    # :class:`~tv.models.TvShelf` already remembers a shelf entry's. A member's
    # own history can open what an action produced only if the row kept the
    # address; rows written before it did carry none, and the history says so by
    # offering nothing to open.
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


class WatchedRemoval(models.Model):
    """A viewing of a film the member took back: which film, which day, from where.

    Kept apart from :class:`Watched` because a viewing taken back in its first hour
    is destroyed with its note, and a source that sent it — an export read again,
    a media server replaying its history — must still find that it was taken back
    rather than put it straight back on the member's diary.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="watched_removals")
    movie = models.ForeignKey(Movie, on_delete=models.CASCADE, related_name="removals")
    watched_date = models.DateTimeField(null=True, blank=True)
    watched_precision = precision_field()
    source = source_field()
    removed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-removed_at", "-pk"]
        constraints = [dated_as_precise("watched_removal")]

    def __str__(self):
        return f"{self.user} · {self.movie} (taken back)"
