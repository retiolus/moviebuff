import logging
from datetime import timedelta
from pathlib import Path

import requests
from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from fedi.audience import visibility_field

logger = logging.getLogger(__name__)


def language_choices():
    return list(settings.LANGUAGES)


def country_choices():
    """The countries a member may read release dates for (a callable: no migration on growth)."""
    from moviebuff.countries import COUNTRIES

    return list(COUNTRIES)


class Appearance(models.TextChoices):
    AUTO = "auto", _("Follow my device")
    LIGHT = "light", _("Light")
    DARK = "dark", _("Dark")


class NotificationSound(models.TextChoices):
    DING = "ding", _("Ding")
    POP = "pop", _("Pop")
    MARIMBA = "marimba", _("Marimba")
    REEL = "reel", _("Reel")


class ReleaseAlerts(models.TextChoices):
    ALL = "all", _("Every version")
    SECURITY = "security", _("Security fixes only")
    NONE = "none", pgettext_lazy("versions heard of", "None")


SIGN_UP_NOTE_MAX = 500
SIGN_UP_KEPT_FOR = timedelta(days=30)
# How long the confirmation link works; past it the request is dropped and its name freed.
CONFIRM_WITHIN = timedelta(hours=24)
# How long a turned-down request is kept, so its applicant sees at sign-in that and why.
REFUSAL_SHOWN_FOR = timedelta(days=30)
REFUSAL_REASON_MAX = 1000
CLOSED_MESSAGE_MAX = 1000


class RegistrationMode(models.TextChoices):
    OPEN = "open", _("Open: anybody can make an account")
    APPROVAL = "approval", _("On approval: a moderator accepts each account")
    CLOSED = "closed", _("Closed: nobody can sign up, except with an invitation")


class Restriction(models.TextChoices):
    """How far the moderators keep a member back, short of erasing the account.

    Suspended accounts are erased when :attr:`UserProfile.restriction_ends_at` comes.
    """

    LIMITED = "limited", _("Limited")
    FROZEN = "frozen", _("Frozen")
    SUSPENDED = "suspended", _("Suspended")
    # The member asked for erasure: hidden like a suspended account; only they may call it off.
    LEAVING = "leaving", _("Leaving")
    # Made for a visitor's import, never signed into: erased unless the visitor signs up.
    GUEST = "guest", _("Guest")


# Out of everybody's sight and doing nothing: a suspension, an account awaiting its erasure, or a
# guest's.
HIDDEN_RESTRICTIONS = (Restriction.SUSPENDED, Restriction.LEAVING, Restriction.GUEST)


SUSPENSION_GRACE = timedelta(days=30)
# How long a guest's import is kept for a sign-up to take over, as the guest agreed to.
GUEST_KEPT_FOR = timedelta(days=7)
# How long the address an account was made from is kept, for a judge to ask for.
ORIGIN_KEPT_FOR = timedelta(days=365)


class SignUpRequest(models.Model):
    """An account asked for and not made yet: nothing of it exists outside this row.

    The password stays hashed and becomes the member's once the account is made.
    """

    username = models.CharField(_("username"), max_length=150, unique=True)
    email = models.EmailField(_("email address"))
    password = models.CharField(max_length=128)
    note = models.TextField(_("why they want to join"), max_length=SIGN_UP_NOTE_MAX, blank=True)
    terms_accepted_at = models.DateTimeField(_("agreed to the terms on"), null=True, blank=True)
    # The language the applicant read the form in, which they are written to in.
    language = models.CharField(max_length=10, blank=True)
    # Decided when the request is made: a later switch to open sign-ups does not skip a moderator.
    needs_approval = models.BooleanField(default=True)
    invite = models.ForeignKey(
        "Invite", null=True, blank=True, on_delete=models.SET_NULL, related_name="sign_ups"
    )
    # Whose sign-up link was followed: named to the newcomer, it lets nobody past moderation.
    invited_via = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sign_ups_brought",
    )
    # The guest account whose imports the new account takes over; asked for by its visitor.
    guest = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sign_ups_taking_over",
    )
    # A SHA-256 of the link's secret, so that reading the table gives no link.
    confirm_token_hash = models.CharField(max_length=64, blank=True)
    confirm_sent_at = models.DateTimeField(null=True, blank=True)
    email_confirmed_at = models.DateTimeField(_("address confirmed on"), null=True, blank=True)
    refused_at = models.DateTimeField(_("turned down on"), null=True, blank=True)
    refusal_reason = models.TextField(max_length=REFUSAL_REASON_MAX, blank=True)
    # Carried to :class:`AccountOrigin` when the account is made, shown nowhere.
    client_ip = models.CharField(max_length=45, blank=True)
    created_at = models.DateTimeField(_("asked on"), auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        verbose_name = _("sign-up request")
        verbose_name_plural = _("sign-up requests")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(refused_at__isnull=False) | models.Q(refusal_reason=""),
                name="users_sign_up_reason_only_when_refused",
            ),
            models.CheckConstraint(
                condition=models.Q(confirm_token_hash="") | models.Q(confirm_sent_at__isnull=False),
                name="users_sign_up_link_has_a_date",
            ),
        ]

    def __str__(self) -> str:
        return self.username

    @property
    def awaits_address(self) -> bool:
        return bool(self.confirm_token_hash)

    @property
    def is_refused(self) -> bool:
        return self.refused_at is not None


class Invite(models.Model):
    """A link that makes an account without a moderator, whatever the server's mode.

    The code is the secret; a use is spent when the account is asked for.
    """

    code = models.CharField(max_length=32, unique=True)
    # The invitation goes with the account: it must not open the server for somebody gone.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="invites"
    )
    created_by_label = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(null=True, blank=True)
    max_uses = models.PositiveIntegerField(null=True, blank=True)
    uses = models.PositiveIntegerField(default=0)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(max_uses__isnull=True) | models.Q(max_uses__gte=1),
                name="users_invite_allows_a_use",
            ),
        ]

    def __str__(self) -> str:
        return f"Invite by {self.created_by_label} on {self.created_at:%Y-%m-%d}"

    def usable(self, now=None) -> bool:
        now = now or timezone.now()
        return (
            self.revoked_at is None
            and (self.expires_at is None or self.expires_at > now)
            and (self.max_uses is None or self.uses < self.max_uses)
        )


class EmailDomainBlock(models.Model):
    domain = models.CharField(max_length=253, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="email_domain_blocks",
    )
    created_by_label = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["domain"]

    def __str__(self) -> str:
        return self.domain


class SignUpSettings(models.Model):
    """How people sign up here, as the moderators set it: one row, or none.

    Without the row, or with ``mode`` blank, ``REGISTRATION_MODE`` from the environment applies.
    """

    mode = models.CharField(max_length=10, choices=RegistrationMode.choices, blank=True)
    reason_required = models.BooleanField(default=False)
    closed_message = models.TextField(max_length=CLOSED_MESSAGE_MAX, blank=True)
    # A visitor may import a history and see its recap before signing up; it costs TMDB calls.
    guest_recaps = models.BooleanField(default=False)
    guest_imports_per_address = models.PositiveSmallIntegerField(
        default=3, validators=[MinValueValidator(1)]
    )
    guest_imports_per_day = models.PositiveIntegerField(
        default=30, validators=[MinValueValidator(1)]
    )
    guest_titles = models.PositiveIntegerField(default=2000, validators=[MinValueValidator(1)])
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name="users_sign_up_settings_is_one"),
        ]

    def __str__(self) -> str:
        return "Sign-up settings"


class WrongAppCode(models.Model):
    """One wrong code from a member's authenticator app, kept for a day.

    In the database, not a cache: an attacker could make a cache drop the guess count.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="wrong_app_codes"
    )
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-at"]
        indexes = [models.Index(fields=["user", "at"])]

    def __str__(self) -> str:
        return f"{self.user} {self.at:%Y-%m-%d %H:%M}"


class UserProfile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    # Empty for an account made before sign-up asked for it, or by hand.
    terms_accepted_at = models.DateTimeField(null=True, blank=True)
    # Who made the invitation the account was made with, as Mastodon keeps it, or
    # whose sign-up link brought the member here (:mod:`users.invitations`).
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="invited_profiles",
    )
    # Set and lifted by the moderators only (moderation.services), never by the member.
    restriction = models.CharField(max_length=10, choices=Restriction.choices, blank=True)
    restriction_ends_at = models.DateTimeField(null=True, blank=True)
    # Empty means "whatever the browser asks for": never store the resolved language.
    # The choices are a callable: no migration when they grow.
    language = models.CharField(max_length=10, blank=True, default="", choices=language_choices)
    # Release-calendar country. Empty follows the reading language: never store the derived one.
    country = models.CharField(max_length=2, blank=True, default="", choices=country_choices)
    # Empty follows the browser, whose last zone is kept beside it (:mod:`moviebuff.time_zones`).
    time_zone = models.CharField(max_length=64, blank=True, default="", db_default="")
    browser_time_zone = models.CharField(max_length=64, blank=True, default="", db_default="")
    # Stored as "auto", not today's device scheme, so a member who never chose follows the device.
    appearance = models.CharField(max_length=5, choices=Appearance.choices, default=Appearance.AUTO)
    swipes_tabs = models.BooleanField(default=True, db_default=True)
    fedi_enabled = models.BooleanField(default=True)
    fedi_discoverable = models.BooleanField(default=True)
    # Whether each new follower waits for this member's say-so; those already following stay.
    approves_followers = models.BooleanField(default=False, db_default=False)
    default_visibility = visibility_field()
    progress_includes_specials = models.BooleanField(default=False)
    watching_clears_watchlist = models.BooleanField(default=True, db_default=True)
    # Posts about an episode past the member's own are folded shut.
    hides_spoilers = models.BooleanField(default=True)
    # How the member treats each kind of sensitive title the server does not hide, where it differs
    # from the server's.
    sensitive_titles = models.JSONField(default=dict, blank=True, db_default={})
    feed_shows_own_posts = models.BooleanField(default=False)
    # The subscribed feed keeps to posts about a title unless the member asks for everything.
    feed_shows_other_topics = models.BooleanField(default=False, db_default=False)
    # Sixty characters is what the rest of the network shows before it truncates.
    display_name = models.CharField(max_length=60, blank=True, default="")
    # Held as typed, never markup: what goes on the wire is built from it, escaped.
    summary = models.TextField(max_length=500, blank=True, default="")
    # Travels as an ``attachment`` with ``rel="me"`` so the linked site can verify the pair.
    website = models.URLField(max_length=200, blank=True, default="")
    gravatar_slug = models.CharField(max_length=255, blank=True, default="")
    avatar_url = models.URLField(blank=True, default="")
    # One instant, not a flag per line: the badge counts what is newer. Null counts everything.
    notifications_seen_at = models.DateTimeField(null=True, blank=True)
    # The last day the member used the site signed in, as Mastodon counts its active users.
    last_seen_on = models.DateField(null=True, blank=True)
    # Which notifications interrupt a device with MovieBuff closed (the page shows all). Off by
    # default for the high-volume three: a member buried in pushes mutes the app in the OS for good.
    push_on_reply = models.BooleanField(default=True)
    push_on_mention = models.BooleanField(default=True)
    push_on_follow = models.BooleanField(default=True)
    push_on_like = models.BooleanField(default=False)
    push_on_boost = models.BooleanField(default=False)
    push_on_accept = models.BooleanField(default=False)
    push_on_moderation = models.BooleanField(default=True)
    push_on_unplaced = models.BooleanField(default=True)
    # The staff's alerts, each offered only to whoever may act on it. A switch off means neither
    # listed nor pushed.
    alert_on_report = models.BooleanField(default=True)
    alert_on_sign_up = models.BooleanField(default=True)
    alert_on_appeal = models.BooleanField(default=True)
    alert_on_held = models.BooleanField(default=True)
    alert_on_joined = models.BooleanField(default=True)
    alert_on_health = models.BooleanField(default=True)
    # Three ways, not a switch: every version, or only those that fix a hole; e-mail goes with it.
    alert_on_release = models.CharField(
        max_length=10, choices=ReleaseAlerts.choices, default=ReleaseAlerts.ALL
    )
    plays_sound = models.BooleanField(default=True)
    notification_sound = models.CharField(
        max_length=10, choices=NotificationSound.choices, default=NotificationSound.DING
    )
    # Secret in the feed's address and its only access control; empty means no feed.
    calendar_token = models.CharField(max_length=64, blank=True, default="", db_default="")
    # What the feed holds and the calendar opens on; null keeps the defaults.
    calendar_choices = models.JSONField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["calendar_token"],
                condition=~models.Q(calendar_token=""),
                name="users_profile_calendar_token_unique",
            )
        ]

    def __str__(self):
        return f"Profile of {self.user}"

    @property
    def name(self) -> str:
        return self.display_name or self.user.username

    def update_avatar_from_gravatar(self) -> bool:
        """Point the picture at what the Gravatar profile names; says whether it could.

        Assigns without writing: the caller's one save sends followers a single Update.
        """
        if not self.gravatar_slug:
            return False
        url = f"{settings.GRAVATAR_PROFILE_ENDPOINT}{self.gravatar_slug}"
        try:
            resp = requests.get(url, timeout=5)
            resp.raise_for_status()
            data = resp.json()
        except Exception:
            return False
        hash_value = data.get("hash")
        if not hash_value:
            return False
        self.avatar_url = (
            f"{settings.GRAVATAR_AVATAR_ENDPOINT}{hash_value}?{settings.GRAVATAR_AVATAR_PARAMS}"
        )
        return True


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_user_profile(sender, instance, created, **kwargs):
    if created:
        UserProfile.objects.create(user=instance)


@receiver(post_save, sender=UserProfile)
def manage_fedi_actor(sender, instance, **kwargs):
    if not settings.ACTIVITYPUB_ENABLED:
        return

    from django.urls import reverse

    from fedi.models import FediActor
    from fedi.utils import absolute_url

    actor = getattr(instance.user, "fediactor", None)
    username = instance.user.username
    base = absolute_url(reverse("actor", args=[username]))
    discoverable = instance.fedi_enabled and instance.fedi_discoverable
    if not actor:
        actor = FediActor.objects.create(
            user=instance.user,
            actor_id=base,
            inbox_url=absolute_url(reverse("inbox", args=[username])),
            outbox_url=absolute_url(reverse("outbox", args=[username])),
            followers_url=absolute_url(reverse("followers", args=[username])),
            following_url=absolute_url(reverse("following", args=[username])),
            discoverable=discoverable,
        )
    elif actor.discoverable != discoverable:
        actor.discoverable = discoverable
        actor.save(update_fields=["discoverable"])


@receiver(post_save, sender=UserProfile)
def announce_profile_change(sender, instance, created, update_fields=None, **kwargs):
    if created or not settings.ACTIVITYPUB_ENABLED:
        return

    from fedi.services.profiles import FEDERATED_FIELDS, publish_profile_update

    # A save naming its columns is taken at its word; one naming none could have written any.
    if update_fields is not None and not (set(update_fields) & FEDERATED_FIELDS):
        return
    publish_profile_update(instance.user, profile=instance)


@receiver(pre_delete, sender=settings.AUTH_USER_MODEL)
def say_goodbye_for(sender, instance, **kwargs):
    """Tell the servers holding this member's posts that the account is going.

    Runs before the cascade destroys the actor and signing key; sent once the deletion commits.
    """
    from fedi.models import FediActivity
    from fedi.services.farewell import (
        deliver_when_the_account_is_gone,
        remember_erasure,
        say_goodbye,
    )
    from fedi.services.profiles import forget_the_person_behind

    actor = getattr(instance, "fediactor", None)
    if not actor:
        return
    actor_id = actor.actor_id
    if getattr(getattr(instance, "userprofile", None), "fedi_enabled", False):
        remember_erasure(instance.username)
    if say_goodbye(instance):
        deliver_when_the_account_is_gone(actor_id)
    # Read before the cascade: likes and boosts are filed under the note they are about.
    their_notes = list(
        FediActivity.objects.filter(actor=actor)
        .exclude(object_id="")
        .values_list("object_id", flat=True)
    )
    # Their name and picture are copied by address (no relation) onto others' notifications,
    # replies and follow rows: no cascade reaches them. Same sweep as for a peer's server gone.
    forget_the_person_behind(actor_id, their_notes=their_notes)


def get_or_create_profile(user):
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile


def language_of(user) -> str:
    """Return the language ``user`` chose to read this server in, or the server's own."""
    profile = getattr(user, "userprofile", None)
    return getattr(profile, "language", "") or settings.LANGUAGE_CODE


class AccountOrigin(models.Model):
    """Where an account was made from and when, kept a year for a judge to ask for.

    French law has a host keep it (décret 2021-1362); no key to the account, so erasure keeps it.
    """

    user_id = models.PositiveIntegerField(db_index=True)
    username = models.CharField(max_length=150)
    ip = models.CharField(max_length=45, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["created_at", "pk"]

    def __str__(self) -> str:
        return f"Origin of {self.username}"


# How long an archive of a member's data can be fetched, and how often one is made.
EXPORT_KEPT_FOR = timedelta(days=7)
EXPORT_EVERY = timedelta(days=1)


class DataExport(models.Model):
    """An archive of what a member keeps here, made out of band for them alone to fetch.

    The file lives under ``EXPORT_DIR``, outside what the web server serves; its name is secret.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="data_exports"
    )
    file_name = models.CharField(max_length=100, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)
    ready_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return f"Export of {self.user_id} on {self.created_at:%Y-%m-%d}"

    @property
    def path(self) -> Path | None:
        # Read back from the database, so a name is never trusted to stay inside the directory.
        if not self.file_name or Path(self.file_name).name != self.file_name:
            return None
        return Path(settings.EXPORT_DIR) / self.file_name


@receiver(post_delete, sender=DataExport)
def remove_the_archive(sender, instance, **kwargs):
    """Delete the file with its row, however the row went.

    After the commit, so a rolled-back deletion does not leave a row pointing at nothing.
    """
    path = instance.path
    if path is not None:
        transaction.on_commit(lambda: _unlink(path))


def _unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as err:
        # Not the exception's text: it names the file, and the file's name is a secret.
        logger.error("Could not delete an archive of a member's data (%s)", type(err).__name__)
