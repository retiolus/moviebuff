"""The people who make films and series, and what each of them did on one."""

from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from movies.utils import tmdb_poster_url


class Person(models.Model):
    """Somebody credited on a title: an actor, a director, a composer.

    Addressed by this server's own id, so another catalogue can be paired without changing links.
    """

    tmdb_id = models.IntegerField(null=True, blank=True, unique=True)
    name = models.CharField(max_length=255)
    tmdb_profile_path = models.TextField(blank=True, default="")
    # TMDB's English word for what the person is mostly credited for ("Acting"), which orders their
    # filmography.
    known_for_department = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "pk"]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("person", args=[self.pk])

    @property
    def portrait_url(self):
        return tmdb_poster_url(self.tmdb_profile_path, size="w185")

    @property
    def portrait_url_large(self):
        return tmdb_poster_url(self.tmdb_profile_path, size="h632")


def _exactly_one_subject():
    """Return the check that a credit names exactly one film, show, season or episode."""
    fields = ("movie", "show", "season", "episode")
    return models.Q(
        *(
            models.Q(**{f"{field}__isnull": field != chosen for field in fields})
            for chosen in fields
        ),
        _connector=models.Q.OR,
    )


class Credit(models.Model):
    """What one person did on one title, as TMDB credits it; replaced whole on each read, never
    edited.
    """

    class Role(models.TextChoices):
        CAST = "cast", _("Cast")
        GUEST = "guest", _("Guest star")
        CREW = "crew", _("Crew")
        CREATOR = "creator", _("Creator")

    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="credits")
    # No index of their own: each subject leads its `uniq_credit_per_*` index, which every lookup
    # and foreign-key check uses.
    movie = models.ForeignKey(
        "movies.Movie",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="credits",
        db_index=False,
    )
    show = models.ForeignKey(
        "tv.TvShow",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="credits",
        db_index=False,
    )
    season = models.ForeignKey(
        "tv.TvSeason",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="credits",
        db_index=False,
    )
    episode = models.ForeignKey(
        "tv.TvEpisode",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="credits",
        db_index=False,
    )
    role = models.CharField(max_length=10, choices=Role.choices)
    # TMDB's English words ("Director", "Directing"): a page translates the known ones.
    job = models.CharField(max_length=100, blank=True, default="")
    department = models.CharField(max_length=40, blank=True, default="")
    character = models.CharField(max_length=500, blank=True, default="")
    # Billing order for the cast, TMDB's order for the crew.
    order = models.PositiveIntegerField(default=0)
    # On a series or a season: how many of its episodes the credit covers.
    episode_count = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["role", "order", "pk"]
        constraints = [
            models.CheckConstraint(condition=_exactly_one_subject(), name="credit_one_subject"),
            *(
                models.UniqueConstraint(
                    fields=[subject, "person", "role", "job"],
                    condition=models.Q(**{f"{subject}__isnull": False}),
                    name=f"uniq_credit_per_{subject}",
                )
                for subject in ("movie", "show", "season", "episode")
            ),
        ]

    def __str__(self):
        return f"{self.person_id} {self.role} {self.job or self.character}".strip()
