"""A member's year, kept as it was and shared by a link only they hand out."""

import datetime

from django.conf import settings
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from fedi.audience import OPEN_VISIBILITIES, Visibility
from moviebuff.visibility import FOR_A_FOLLOWER, sayable_in


class Recap(models.Model):
    """One member's recap of a year, read by anyone with its key; taking it back deletes the row."""

    class Audience(models.TextChoices):
        PUBLIC = "public", _("Public entries")
        FOLLOWERS = "followers", _("And those for followers")
        EVERYTHING = "everything", _("Everything, private entries included")

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="recaps"
    )
    year = models.PositiveSmallIntegerField()
    # Long enough that nobody finds a recap by guessing; see services.new_key.
    key = models.CharField(max_length=32, unique=True, editable=False)
    audience = models.CharField(max_length=10, choices=Audience.choices, default=Audience.PUBLIC)
    # moviebuff.year_facts.snapshot of the year, as it stood at made_at.
    facts = models.JSONField()
    made_at = models.DateTimeField()
    # The link preview's picture, drawn by recap.tasks; empty until then or if it could not be.
    card = models.BinaryField(null=True, blank=True, editable=False)
    card_drawn_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-year"]
        constraints = [
            models.UniqueConstraint(fields=["user", "year"], name="uniq_recap_per_year"),
            models.CheckConstraint(
                condition=models.Q(audience__in=["public", "followers", "everything"]),
                name="recap_known_audience",
            ),
        ]

    def __str__(self):
        return f"{self.user} · {self.year}"

    def get_absolute_url(self):
        return reverse("recap", args=[self.key])

    def get_card_url(self):
        return reverse("recap_card", args=[self.key])

    def stops_on(self) -> datetime.date | None:
        """The day it was made on, in the zone days are counted in, while its year still ran."""
        day = timezone.localtime(self.made_at).date()
        return day if day.year == self.year else None

    @property
    def visible(self) -> tuple[str, ...] | None:
        """The visibilities of the entries this recap counts, ``None`` for all."""
        return {
            self.Audience.PUBLIC: OPEN_VISIBILITIES,
            self.Audience.FOLLOWERS: FOR_A_FOLLOWER,
        }.get(self.audience)

    @property
    def discreet_visibilities(self) -> list[str]:
        """Who a post of it reaches without showing an entry to anyone it was kept from."""
        counted = set(self.visible or Visibility.values)
        return [
            visibility
            for visibility in Visibility.values
            if visibility != Visibility.DIRECT and counted <= set(sayable_in(visibility))
        ]


# Who a recap's post may reach, whatever entries it counts: its member chose them.
POST_VISIBILITIES = [Visibility.PUBLIC, Visibility.UNLISTED, Visibility.FOLLOWERS]

# The horizontal picture, named beside the stories' moments where a member picks pictures.
POST = "post"


class Moment(models.TextChoices):
    """What one of a recap's stories shows, in the order they are read."""

    SUMMARY = "summary", _("Summary")
    MOVIES = "movies", _("Movies")
    BEST = "best", _("Best rated")
    GENRES = "genres", _("Genres")
    SERIES = "series", _("Series")


class RecapPicture(models.Model):
    """One of a recap's stories, a picture to share; drawn by recap.tasks with the recap's card."""

    recap = models.ForeignKey(Recap, on_delete=models.CASCADE, related_name="pictures")
    moment = models.CharField(max_length=7, choices=Moment.choices)
    png = models.BinaryField(editable=False)

    class Meta:
        # Written in the order the stories are read.
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["recap", "moment"], name="uniq_recap_picture"),
            models.CheckConstraint(
                condition=models.Q(moment__in=Moment.values),
                name="recap_picture_known_moment",
            ),
        ]

    def __str__(self):
        return f"{self.recap} · {self.moment}"


class BannerDismissal(models.Model):
    """A member who closed the banner announcing a year's recap, on every device of theirs."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="recap_banners_closed"
    )
    year = models.PositiveSmallIntegerField()
    # Moved to each closing; the January reminder heeds only a closing made after the year.
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-year"]
        constraints = [
            models.UniqueConstraint(fields=["user", "year"], name="uniq_recap_banner_closed")
        ]

    def __str__(self):
        return f"{self.user} · {self.year}"
