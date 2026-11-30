"""Lists of films and series a member makes, and who else may read or change them.

Shaped after NeoDB's collection; visibility uses Mastodon's four wire degrees.
"""

from django.conf import settings
from django.core.validators import MaxLengthValidator
from django.db import models
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from fedi.audience import DIRECT_AUDIENCE, FOLLOWERS_AUDIENCE, PUBLIC_AUDIENCE
from movies.models import Movie
from tv.models import TvShow

TITLE_MAX_LENGTH = 255
NOTE_MAX_LENGTH = 1000
# The description travels twice in the post (Note text and collection brief), and NeoDB refuses an
# inbox body over 50 KiB.
DESCRIPTION_MAX_LENGTH = 2000


class Visibility(models.TextChoices):
    """Who may read a list, in the words an activity's addressing uses.

    Unlisted is public to holders of the address, off timelines; Private is Mastodon's "direct".
    """

    PUBLIC = PUBLIC_AUDIENCE, _("Public")
    UNLISTED = "unlisted", _("Unlisted")
    FOLLOWERS = FOLLOWERS_AUDIENCE, _("Followers only")
    PRIVATE = DIRECT_AUDIENCE, _("Private")


# The degrees anybody may read without being anyone in particular.
OPEN_VISIBILITIES = (Visibility.PUBLIC, Visibility.UNLISTED)


class List(models.Model):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="lists"
    )
    title = models.CharField(max_length=TITLE_MAX_LENGTH)
    # A TextField's max_length reaches its form field only; the validator is what full_clean checks.
    description = models.TextField(
        blank=True,
        default="",
        max_length=DESCRIPTION_MAX_LENGTH,
        validators=[MaxLengthValidator(DESCRIPTION_MAX_LENGTH)],
    )
    visibility = models.CharField(
        max_length=10, choices=Visibility.choices, default=Visibility.PUBLIC
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # When what the list says last changed. Moved by lists.services only: it is the `updated` a peer
    # keeps its copy by.
    updated_at = models.DateTimeField(default=timezone.now)
    # The post the list is published in, while it stands; see fedi.services.list_notes.
    fedi_note_uuid = models.UUIDField(null=True, blank=True, editable=False)
    activity = models.ForeignKey(
        "fedi.FediActivity",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        editable=False,
    )
    # The updated_at that post was last written from: behind it while a change waits.
    note_updated_at = models.DateTimeField(null=True, blank=True, editable=False)
    # Whether the list's first post is news: set by every change, not for lists predating
    # federation.
    news = models.BooleanField(default=True, db_default=False, editable=False)

    class Meta:
        ordering = ["title", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(visibility__in=Visibility.values), name="lists_list_known_visibility"
            ),
        ]

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("list_detail", args=[self.pk])


class ListEntry(models.Model):
    """One work on a list: a film or a whole series, never a season or an episode."""

    list = models.ForeignKey(List, on_delete=models.CASCADE, related_name="entries")
    movie = models.ForeignKey(
        Movie, null=True, blank=True, on_delete=models.CASCADE, related_name="list_entries"
    )
    show = models.ForeignKey(
        TvShow, null=True, blank=True, on_delete=models.CASCADE, related_name="list_entries"
    )
    # Place in the editors' order. Not unique: moving rewrites the run, and ties fall back to
    # insertion order.
    position = models.PositiveIntegerField(default=0)
    note = models.TextField(blank=True, default="", max_length=NOTE_MAX_LENGTH)
    # Who put it there. Kept when they leave, emptied when their account goes, so the shared list
    # survives.
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="list_entries_added",
    )
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(movie__isnull=False, show__isnull=True)
                    | Q(movie__isnull=True, show__isnull=False)
                ),
                name="lists_entry_one_work",
            ),
            models.UniqueConstraint(
                fields=["list", "movie"],
                condition=Q(movie__isnull=False),
                name="lists_entry_movie_once",
            ),
            models.UniqueConstraint(
                fields=["list", "show"],
                condition=Q(show__isnull=False),
                name="lists_entry_show_once",
            ),
        ]

    def __str__(self):
        return f"{self.work} on {self.list}"

    @property
    def work(self):
        """Return the film or the series this entry is."""
        return self.movie or self.show


class Role(models.TextChoices):
    VIEWER = "viewer", _("Can view")
    EDITOR = "editor", _("Can edit")


class ListMember(models.Model):
    """An account the owner shared the list with, and what it may do there.

    Viewer reads; editor changes content, order, notes, title; only the owner shares or deletes.
    """

    list = models.ForeignKey(List, on_delete=models.CASCADE, related_name="members")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="list_memberships"
    )
    role = models.CharField(max_length=10, choices=Role.choices, default=Role.VIEWER)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["added_at", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["list", "user"], name="lists_member_once"),
            models.CheckConstraint(
                condition=Q(role__in=Role.values), name="lists_member_known_role"
            ),
        ]

    def __str__(self):
        return f"{self.user} ({self.role}) on {self.list}"
