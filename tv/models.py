"""Catalogue, identity and tracking for TV shows, seasons and episodes.

The movie catalogue is anchored on TMDB, and so is this one: identity is the one
thing two federated catalogues have to agree on. Everything a source numbers its
own way — season and episode numbers, absolute ordering — is kept strictly apart
from that identity, in :class:`TvSourceNumbering`, which only ever points back at
it and never reaches the wire.

Phase 0 lays the schema and the resolver. No URL, no signal and no ActivityPub
type is wired to any of it yet; the federation-facing tables exist only so the
whole shape settles in one migration.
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

# Aliased: where a *viewing* came from is :func:`moviebuff.viewings.source_field`.
# Where the pairing of an *id* came from is a different question with a different
# set of answers, and the two must not be spelled alike here.
from moviebuff.shelf_rows import ShelfQuerySet, ViewingManager
from moviebuff.viewing_dates import NEWEST_FIRST, dated_as_precise, precision_field
from moviebuff.viewings import source_field
from movies.utils import tmdb_poster_url

# The order an episode list is presented in. The token names a source and its
# scheme together, because one source can expose several (TheTVDB aired vs DVD).
# Only ``tmdb_aired`` is canonical; the rest are display projections laid over the
# canonical episodes through TvSourceNumbering, and none of them reaches the wire.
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

# Where a subject is catalogued outside this server. ``tmdb`` and ``tmdb_episode``
# are the canonical anchors: they live on the rows themselves (TvShow.tmdb_id,
# TvEpisode.tmdb_episode_id), and identity stays single-homed only if they never
# also appear on :class:`TvExternalId`. They are kept as constants — the resolver
# routes them to the row anchors — but they are NOT in NAMED_PROVIDERS, and a DB
# constraint forbids them on the secondary table. Every other id is a secondary
# one held there, serving dedup and the external scrobble seam at once. Beside
# the named ones it holds every other identifier Wikidata gives a series, under
# the number of the property stating it, as :mod:`movies.models` explains.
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
# The canonical anchors are deliberately excluded (see above).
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


def _exactly_one_container():
    """Return the check that exactly one of show/season is set.

    The two tables that stand for a *container* — what a member set aside to
    watch, and how far they have got through it — name a show or a season and
    never an episode. An episode is atomic: it is seen or it is not, and neither
    an intention nor a progress has anything to say about one. Keeping the rule
    in the database rather than in the templates is what stops a stray POST from
    filing a standing nobody can read back.
    """
    return models.Q(show__isnull=False, season__isnull=True) | models.Q(
        show__isnull=True, season__isnull=False
    )


def _rating_range():
    """Return the check that a rating, when given, sits within 0–5."""
    return models.Q(rating__isnull=True) | models.Q(rating__gte=0.0, rating__lte=5.0)


class SubjectMixin:
    """Shared behaviour for a row that names exactly one show, season or episode.

    The database enforces the rule with a CheckConstraint; this adds the reverse
    reading — which level a row is about — and a guard that fails early with a
    readable message rather than a raw constraint violation.

    Two of the tables that use it name a container only, and carry no episode
    column at all; the reads below reach for one through :func:`getattr` so the
    same mixin serves both shapes rather than being copied for the second.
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
    # Title and summary in each language the site speaks — see
    # ``Movie.translations``, which this is the series' side of.
    translations = models.JSONField(null=True, blank=True, default=None)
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
    # Where a subscription carries it, per country, the way a film's is kept.
    # A show also carries the network that airs it in ``networks`` above; the
    # two are different facts and a calendar shows whichever it has.
    watch_providers = models.JSONField(default=dict, blank=True)
    # When the calendar last asked TMDB about this series' announced episodes.
    # It has to be a column of its own: ``updated_at`` is ``auto_now`` and any
    # save at all resets it, which would make every write look like a check.
    calendar_checked_at = models.DateTimeField(null=True, blank=True)
    # When Wikidata is next to be asked which identifiers this series carries:
    # empty until it first is, a month on once it has answered, and the moment
    # an item edited too recently to be kept will have stood long enough.
    wikidata_due_at = models.DateTimeField(null=True, blank=True)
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
    # Name and summary in each other language the site speaks —
    # ``{"fr": {"title": …, "overview": …}}``, null until TMDB has been asked.
    # See ``TvShow.translations``; a page reads :attr:`display_name`.
    translations = models.JSONField(null=True, blank=True, default=None)
    # Whether the season was last read with its credits. One read before they
    # were asked for looks complete and would never be read again; this has it
    # read once more, the next time it is opened.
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
    # Name and summary in each other language the site speaks —
    # ``{"fr": {"title": …, "overview": …}}``, null until TMDB has been asked.
    # See ``TvShow.translations``; a page reads :attr:`display_name`.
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
        # What a calendar asks for, and the one date in this app nothing indexed:
        # every episode airing between two days, across a shelf of shows.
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
    """Return the trio-of-FK field naming a catalogue object's level.

    The tracking tables (:class:`TvWatch` and the catalogue's own) reach a show,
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


def container_field(subject):
    """Return the field naming a container's level — ``"show"`` or ``"season"``.

    What :func:`subject_field` is to the three-level tables, for the two that
    refuse an episode. Raising here rather than quietly filtering on a column
    that does not exist is what keeps "an episode has no intention and no
    progress of its own" a rule stated once, in the place every writer and
    reader of those tables already goes through.
    """
    if isinstance(subject, TvEpisode):
        raise TypeError(f"{subject!r} is an episode: it holds no shelf of its own")
    return subject_field(subject)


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
    provider = models.CharField(
        max_length=20,
        validators=[RegexValidator(provider_pattern(NAMED_PROVIDERS))],
    )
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
    """One source's numbering of a canonical episode.

    The tracked unit is always the canonical (TMDB) episode. This records what a
    source calls it — TheTVDB S11E3 for what TMDB airs as S10E1 — so a view can
    show either numbering without a second copy of the episode, and a scrobble
    numbered a source's way resolves back to the same canonical row. It never
    reaches the wire, and what a member tracks is always the row it points at.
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


class TvWatchlist(SubjectMixin, models.Model):
    """A show or a season a member means to watch — an intention, nothing more.

    One of the two axes a member's standing on a series is read along, and the
    only one they write by hand. It says what they mean to do, never what they
    have done: :class:`TvProgress` answers that, and the two are independent on
    purpose — a series watched to the end can be set aside again to be rewatched,
    which one column holding both could not express.

    This is the shape :class:`~movies.models.Watchlist` already has for films,
    brought back to the series after they were folded into a single ``state``
    column. An episode is refused: one sets a series or a season aside, never a
    single S3E7.

    The note this addition was published as is remembered here so a member's own
    history can open what the action produced. What was said was true when it was
    said, and taking a series off a list is not a reason to reach into everybody
    else's server and unsay it — so a row taken off the list is marked
    ``removed_at`` and kept, rather than destroyed. The shelf reads the rows still
    standing; the history reads them all, which is the only way a member's own page
    can still show a gesture whose note is out there being read.

    Taking it off and putting it back is therefore two gestures and two rows, not
    one row resurrected: the uniqueness that matters is one *live* entry per member
    and subject, which is what the constraints say.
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
    # When the member took it back off, or null while it is still on the list.
    removed_at = models.DateTimeField(null=True, blank=True)
    # Federation linkage, mirroring movies.Watchlist and TvWatch: the stable note
    # a peer dereferences and the activity that carries it.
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
    """How far a member has got through a show or a season — a fact, not a wish.

    The other axis: where a member stands on a container, worked out from the
    episode viewings underneath and kept in one column so every shelf, profile and
    card reads it rather than counting episodes for each of two hundred series.
    :func:`tv.services.progress.recompute_progress` is the writer that derives it, after
    every write that moves an episode; ``rebuild_tv_progress`` rebuilds the lot.

    ``derived`` is what tells the two apart, and it earns its column at the moment
    a member unticks their last episode. Without it the row left behind cannot say
    whether ``watching`` was a count nobody is left to support — and so should go —
    or a sentence the member typed, which nothing under it may take back.

    A count always outranks the word once there is something to count: watching an
    episode of a series set to ``dropped`` says plainly enough that it was not
    dropped after all.

    There is no ``watchlist`` here any more — that is an intention and lives in
    :class:`TvWatchlist` — and no rating or review either: those sat on this table
    unwritten by any code path while the federation read them onto the wire. A
    grade is a thing said about a viewing, and :class:`TvWatch` is where a viewing
    lives.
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
    # Whether a count wrote this or a member did — see the class docstring. A row
    # written by hand is left alone until an episode moves under it.
    derived = models.BooleanField(default=False)
    # When the member took their own standing back, or null while it stands. Only
    # ever set on a row they typed: a counted one is nobody's gesture, so it has
    # no history to leave behind and goes when the count stops supporting it.
    removed_at = models.DateTimeField(null=True, blank=True)
    # Federation linkage. A derived standing never publishes: the viewing that got
    # there is the statement, and saying it twice would be one note too many.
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
    # Null when the member does not remember; see :mod:`moviebuff.viewing_dates`.
    watched_date = models.DateTimeField(null=True, blank=True)
    watched_precision = precision_field()
    rating = models.FloatField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0.0), MaxValueValidator(5.0)],
    )
    review = models.TextField(blank=True, default="", max_length=2000)
    # The author saying the review gives the episode away. It travels as a
    # content warning, and folds the words here for every reader but them.
    spoiler = models.BooleanField(default=False)
    source = source_field()
    # The provider's own id for this viewing event, so a replay lands on the same
    # row. Empty for a manual log, which is why the uniqueness below is partial.
    source_ref = models.CharField(max_length=255, blank=True, default="")
    # Which scheme the source numbered the viewing by, kept as provenance.
    source_numbering = models.CharField(max_length=20, blank=True, default="")
    # The run this tick belongs to, when it was ticked off one at a time. A tick
    # inside a run raises no note of its own — the run's note speaks for it — and
    # a viewing that is graded or reviewed leaves the run to speak for itself.
    session = models.ForeignKey(
        "tv.TvWatchSession",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ticks",
        editable=False,
    )
    # The viewing that swept this tick in, when it was written by marking the season
    # or the series above it rather than by anybody ticking it. Recorded rather
    # than inferred from a shared date: a season finished weeks later is redated
    # to the day it was finished, and a history that matched on the date would
    # unfold every tick the moment that happened.
    swept_by = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="swept",
        editable=False,
    )
    # Federation linkage, mirroring movies.Watched (see TvWatchlist above).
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
    # When the member took this viewing back, or null while it counts. A viewing
    # is kept rather than destroyed for the same reason a shelf entry is: the note
    # it published is still being read, and their own history is the one page that
    # has to go on showing it.
    removed_at = models.DateTimeField(null=True, blank=True)

    # Forgetting is the default here — see ViewingManager for why.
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


class TvWatchRemoval(SubjectMixin, models.Model):
    """A viewing of a series, a season or an episode the member took back.

    The series' counterpart of :class:`movies.models.WatchedRemoval`, kept for the
    same reason: a viewing taken back in its first hour is destroyed, and a source
    that sent it must still find that it was taken back.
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

    Ticking episodes one at a time used to raise one note each, so an evening
    spent on a season arrived at everybody else's server as ten posts. A film
    watched the same evening is one. The difference was never anything anybody
    meant; it fell out of each viewing carrying its own note.

    A session is what a note is attached to instead. The first tick raises it; every
    later tick inside a window rewrites the same note in place — the same address,
    the same thread, whatever it has collected — until the window closes and the
    next tick opens a session of its own. The post is published at once rather
    than held back, because a journal that arrives three hours late is a worse
    thing than a journal that grows.

    Its subject is the nearest thing that holds everything ticked: one episode is
    itself, and several in a season are the season. It never climbs past that —
    a tick in another season opens a run of its own, because the season behind
    has been said and what crosses is the start of something else. That is always
    defined, and it is what the note's link opens — so a reader who follows a
    post about finishing season one lands on season one.

    Only bare ticks join. A member who grades or reviews an episode has said
    something about that episode, and it leaves the run to carry its own note,
    which can be answered on its own.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tv_watch_sessions"
    )
    # The series the window is scoped to, kept apart from the subject below: two
    # series watched the same evening are two runs, and the subject moves as the
    # run grows while this does not.
    series = models.ForeignKey(TvShow, on_delete=models.CASCADE, related_name="watch_sessions")
    # What the run is about now — the nearest thing holding all of it.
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
    # What the window is measured from, and why it is stored rather than read off
    # the newest tick: a tick can be deleted, and a run must not reopen because of
    # it.
    last_tick_at = models.DateTimeField()
    # When the run stopped taking ticks, or null while it is still taking them.
    # The window is what decides it, but a window is a comparison and a comparison
    # is not something a database can hold anybody to: this column is, and the
    # constraint below leans on it so that one run per member and series stands
    # open at a time. Written by the next tick to arrive rather than by a clock —
    # nothing else is watching, and a run nobody has added to has not ended, it is
    # merely over.
    closed_at = models.DateTimeField(null=True, blank=True)
    # Federation linkage, as every other note-bearing row keeps it.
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
            # An evening is one run, and this is what makes that true of the
            # database rather than of the code that reads it. A media server
            # marking a season played sends an event per episode in the same
            # second; two workers reading "no run open" at the same instant used
            # to open one each and publish two posts for one evening, and nothing
            # afterwards could tell they were the same sitting.
            models.UniqueConstraint(
                fields=["user", "series"],
                condition=models.Q(closed_at__isnull=True),
                name="uniq_tv_watch_session_open",
            ),
        ]
        indexes = [
            # How a tick finds the run it belongs to: this member, this series,
            # most recently touched first.
            models.Index(fields=["user", "series", "-last_tick_at"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.user_id}:{self.series_id}@{self.last_tick_at:%Y-%m-%d %H:%M}"

    def clean(self):
        self._validate_subject()


class TvAlias(SubjectMixin, models.Model):
    """Another address that names this subject — the TV analogue of MovieAlias.

    A catalogue numbers its own seasons, so the only durable way to know that
    its page and ours are the same season is to remember the pairing once it has
    been worked out. Without it, drawing a card would mean going and asking
    again, and a page render never leaves this server — so every entry from a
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
    """An entry a peer published about a show, season or episode.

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
    # The warning its author put over the note (``summary``), as plain text: the
    # words are folded behind it wherever they are drawn.
    warning = models.TextField(blank=True, default="", db_default="")
    # {wishlist, progress, complete, dropped} — the watchState the entry carried.
    watch_state = models.CharField(max_length=10, blank=True, default="")
    # The same four words, but about the series rather than about the subject —
    # the ``tv.stands`` a note carries. An episode is atomic, so its own
    # ``watchState`` is "complete" whatever the series is doing, and without this
    # a peer who only ever logged episodes could not be told apart from one who
    # had given the series up. Empty on an entry about the series itself, whose
    # ``watch_state`` already says it, and on every note that does not carry it.
    stands = models.CharField(max_length=10, blank=True, default="")
    watched_date = models.DateField(null=True, blank=True)
    published = models.DateTimeField(null=True, blank=True)
    url = models.URLField(blank=True)
    # Who the note it was read from was written for — see :mod:`fedi.audience`.
    # Only a public one is shown on a title's page or counted in its average.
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
