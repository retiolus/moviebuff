"""A member's year, kept as it was and shared by a link only they hand out."""

from django.conf import settings
from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from fedi.audience import OPEN_VISIBILITIES
from moviebuff.visibility import FOR_A_FOLLOWER


class Recap(models.Model):
    """One member's recap of one year: the facts on the day it was made, and its key.

    Whoever has the key reads it, with no account; nothing else leads to it.
    Taking it back deletes the row, so the old key opens nothing and a new
    recap gets a new one.
    """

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
    # The picture a link preview shows, drawn after made_at by recap.tasks; empty
    # until then, and whenever the posters it needs could not be drawn at all.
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

    @property
    def visible(self) -> tuple[str, ...] | None:
        """The visibilities of the entries this recap counts, ``None`` for all."""
        return {
            self.Audience.PUBLIC: OPEN_VISIBILITIES,
            self.Audience.FOLLOWERS: FOR_A_FOLLOWER,
        }.get(self.audience)


class BannerDismissal(models.Model):
    """A member who closed the banner telling them their recap of a year is ready.

    Kept on the account, so no device of theirs shows it again.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="recap_banners_closed"
    )
    year = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-year"]
        constraints = [
            models.UniqueConstraint(fields=["user", "year"], name="uniq_recap_banner_closed")
        ]

    def __str__(self):
        return f"{self.user} · {self.year}"
