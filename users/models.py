import logging
from datetime import timedelta
from pathlib import Path

import requests
from django.conf import settings
from django.db import models, transaction
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from fedi.audience import visibility_field

logger = logging.getLogger(__name__)


def language_choices():
    """The languages this server is translated into, as the profile field's options."""
    return list(settings.LANGUAGES)


def country_choices():
    """The countries a member may read release dates for.

    A callable for the same reason ``language_choices`` is one: the list grows,
    and growing it must not write a migration that only restates it.
    """
    from moviebuff.countries import COUNTRIES

    return list(COUNTRIES)


class Appearance(models.TextChoices):
    """Which of the theme's two schemes a member reads the site in."""

    AUTO = "auto", _("Follow my device")
    LIGHT = "light", _("Light")
    DARK = "dark", _("Dark")


class NotificationSound(models.TextChoices):
    """What a page left open in a background tab plays when a notification arrives."""

    DING = "ding", _("Ding")
    POP = "pop", _("Pop")
    MARIMBA = "marimba", _("Marimba")
    REEL = "reel", _("Reel")


class ReleaseAlerts(models.TextChoices):
    """Which new versions of MovieBuff whoever manages the server is told of."""

    ALL = "all", _("Every version")
    SECURITY = "security", _("Security fixes only")
    NONE = "none", pgettext_lazy("versions heard of", "None")


# How much an applicant may say about why they want to join: a few lines for a
# moderator to read, not a letter.
SIGN_UP_NOTE_MAX = 500
# How long a sign-up nobody answers is kept (see users.services.expire_sign_ups).
SIGN_UP_KEPT_FOR = timedelta(days=30)
# How long the link that confirms an applicant's address works. A request whose
# address is not confirmed by then is dropped, and its name freed.
CONFIRM_WITHIN = timedelta(hours=24)
# How long a turned-down request is kept, so that whoever has its password is
# told at the sign-in page that it was turned down, and why.
REFUSAL_SHOWN_FOR = timedelta(days=30)
# How much a moderator may say of why a request was turned down, or of why
# sign-ups are closed.
REFUSAL_REASON_MAX = 1000
CLOSED_MESSAGE_MAX = 1000


class RegistrationMode(models.TextChoices):
    OPEN = "open", _("Open: anybody can make an account")
    APPROVAL = "approval", _("On approval: a moderator accepts each account")
    CLOSED = "closed", _("Closed: nobody can sign up, except with an invitation")


class Restriction(models.TextChoices):
    """How far the moderators keep a member back, short of erasing the account.

    Limited, what they post stays off the feeds of whoever does not follow them,
    here and on other servers; frozen, they read but write and send nothing;
    suspended, they reach only the page that says so, nobody reaches them, and
    the account is erased when :attr:`UserProfile.restriction_ends_at` comes.
    """

    LIMITED = "limited", _("Limited")
    FROZEN = "frozen", _("Frozen")
    SUSPENDED = "suspended", _("Suspended")
    # The member asked for their account to be erased: hidden as a suspended one
    # is until then, and only they may call it off.
    LEAVING = "leaving", _("Leaving")


# Out of everybody's sight, and doing nothing: what a suspension is, and what an
# account whose member asked for its erasure is until it goes.
HIDDEN_RESTRICTIONS = (Restriction.SUSPENDED, Restriction.LEAVING)


# How long a suspended account is kept before it is erased: time for its member
# to read why, and for a mistake to be undone.
SUSPENSION_GRACE = timedelta(days=30)
# How long the address an account was made from is kept, for a judge to ask for.
ORIGIN_KEPT_FOR = timedelta(days=365)


class SignUpRequest(models.Model):
    """An account asked for and not made yet.

    Nothing of it exists outside this row — no member, no profile, no actor — so
    an account that is never made was never findable from anywhere. The password
    is kept the way Django keeps one, hashed, and becomes the member's when the
    account is made.

    A request waits for its applicant to confirm their address while it carries
    a confirmation link (``confirm_token_hash``), which it only does on a server
    that can send e-mail; then for a moderator, if ``needs_approval``; then the
    account is made. A request a moderator turned down stays a while, holding its
    name, so its applicant can learn why.
    """

    username = models.CharField(_("username"), max_length=150, unique=True)
    email = models.EmailField(_("email address"))
    password = models.CharField(max_length=128)
    note = models.TextField(_("why they want to join"), max_length=SIGN_UP_NOTE_MAX, blank=True)
    # When the applicant agreed to the server's rules and terms, carried to the
    # account once it is made.
    terms_accepted_at = models.DateTimeField(_("agreed to the terms on"), null=True, blank=True)
    # What the applicant read the form in, which is what they are written to in.
    language = models.CharField(max_length=10, blank=True)
    # Decided when the request is made: a server switched to open sign-ups since
    # still has a moderator answer what was asked of one.
    needs_approval = models.BooleanField(default=True)
    invite = models.ForeignKey(
        "Invite", null=True, blank=True, on_delete=models.SET_NULL, related_name="sign_ups"
    )
    # A SHA-256 of the link's secret, so that reading the table gives no link.
    confirm_token_hash = models.CharField(max_length=64, blank=True)
    confirm_sent_at = models.DateTimeField(null=True, blank=True)
    email_confirmed_at = models.DateTimeField(_("address confirmed on"), null=True, blank=True)
    refused_at = models.DateTimeField(_("turned down on"), null=True, blank=True)
    refusal_reason = models.TextField(max_length=REFUSAL_REASON_MAX, blank=True)
    # The address the request came from, carried to :class:`AccountOrigin` when the
    # account is made, and shown nowhere.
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

    Its code is the secret: whoever has the link may use it, until it runs out of
    uses or of time, or is revoked. A use is spent when the account is asked for.
    """

    code = models.CharField(max_length=32, unique=True)
    # An invitation goes with the account that made it: a link should not open
    # the server in the name of somebody no longer on it.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="invites"
    )
    # Shown to whoever follows the link, and to the moderators.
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
    """A provider of e-mail addresses nobody may sign up with, its subdomains included."""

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

    Without the row, or with ``mode`` blank, the mode is ``REGISTRATION_MODE``
    from the environment, which stays the default and never changes on its own.
    """

    mode = models.CharField(max_length=10, choices=RegistrationMode.choices, blank=True)
    reason_required = models.BooleanField(default=False)
    # Shown on the sign-up page while sign-ups are closed, in the server's language.
    closed_message = models.TextField(max_length=CLOSED_MESSAGE_MAX, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name="users_sign_up_settings_is_one"),
        ]

    def __str__(self) -> str:
        return "Sign-up settings"


class WrongAppCode(models.Model):
    """One wrong code from a member's authenticator app, kept for a day.

    In the database rather than in a cache, because what it limits is guessing:
    a count a cache can drop to make room is a limit an attacker can make it drop.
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
    # When the member agreed to the server's rules and terms at sign-up. Empty for
    # an account made before sign-up asked for it, or made by hand.
    terms_accepted_at = models.DateTimeField(null=True, blank=True)
    # Who made the invitation the account was made with, as Mastodon keeps it.
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="invited_profiles",
    )
    # Set and lifted by the moderators only (moderation.services), never by the member.
    restriction = models.CharField(max_length=10, choices=Restriction.choices, blank=True)
    # When a limit or a freeze ends on its own, or when a suspended account is erased.
    restriction_ends_at = models.DateTimeField(null=True, blank=True)
    # Empty means "whatever the browser asks for", which is what a member who has
    # never opened the setting gets. Storing the resolved language instead would
    # freeze today's header into a choice they never made. The choices are a
    # callable so that adding a language to settings.LANGUAGES does not write a
    # migration that only restates the list.
    language = models.CharField(max_length=10, blank=True, default="", choices=language_choices)
    # Which country's cinema, streaming and disc dates the release calendar
    # shows. Empty means "follow the language I read in", the way the language
    # above means "follow my browser" — and for the same reason: storing the
    # country worked out from today's language would outlive the language.
    country = models.CharField(max_length=2, blank=True, default="", choices=country_choices)
    # Stored as "auto" rather than as the scheme the device asked for today, so
    # a member who never chose follows their device from one hour to the next.
    appearance = models.CharField(max_length=5, choices=Appearance.choices, default=Appearance.AUTO)
    fedi_enabled = models.BooleanField(default=True)
    fedi_discoverable = models.BooleanField(default=True)
    # Whether every new follower waits for this member's say-so, which is what
    # makes a post for followers one for people they chose. Those already
    # following stay: locking is about who comes in next.
    approves_followers = models.BooleanField(default=False, db_default=False)
    # Who may read this member's entries when they say nothing else: a viewing
    # ticked in one tap, an import, what a media server reports. See
    # :class:`fedi.audience.Visibility`.
    default_visibility = visibility_field()
    fedi_watchlist = models.BooleanField(default=True)
    fedi_watched = models.BooleanField(default=True)
    fedi_rating_review = models.BooleanField(default=True)
    # Specials (a show's season 0) sit outside the run a member is really tracking,
    # so by default they are left out of a show's progress: everything but the
    # specials watched reads as complete. A completionist turns them back in.
    progress_includes_specials = models.BooleanField(default=False)
    # A post about an episode past the one a member has reached is folded shut
    # until they open it. On by default, since the harm is done before anyone
    # could think to turn it on; some would rather read everything, and can.
    hides_spoilers = models.BooleanField(default=True)
    # A member follows other people, not themselves, so the feed of accounts
    # they follow holds everything except what they wrote. Some want to read
    # their own posts beside the rest — as everybody else reads them — and say
    # so on the feed itself. Off until they do: it is a feed of other people.
    feed_shows_own_posts = models.BooleanField(default=False)
    # What a member calls themselves, as against the handle they signed up
    # with. Sixty characters is what the rest of the network shows before it
    # truncates, and a name nobody can read whole is a name nobody chose.
    display_name = models.CharField(max_length=60, blank=True, default="")
    # A few words under the name. Held as the text that was typed, never as
    # markup: what goes on the wire is built from it, escaped, at that point.
    summary = models.TextField(max_length=500, blank=True, default="")
    # The one link a profile carries. It travels as an ``attachment`` the rest
    # of the Fediverse already reads, and carries ``rel="me"`` so the site at
    # the other end can point back and have the pair verified.
    website = models.URLField(max_length=200, blank=True, default="")
    gravatar_slug = models.CharField(max_length=255, blank=True, default="")
    avatar_url = models.URLField(blank=True, default="")
    # How far down the notifications this member has read. One instant rather
    # than a flag on every line: what the badge counts is everything newer than
    # this, and opening the page moves it, which is the whole of the state a
    # reader ever wanted kept. Null until the page has been opened once, and
    # then everything counts — which is right, because nothing has been seen.
    notifications_seen_at = models.DateTimeField(null=True, blank=True)
    # Which notifications are worth interrupting somebody for. Only these reach
    # a device that has MovieBuff closed; the page shows all of them either way.
    # Off by default for the three that arrive in numbers — being made to look
    # at a phone because somebody liked a review from 2019 is how a member comes
    # to switch the whole thing off at the operating system, where it never gets
    # switched back on.
    push_on_reply = models.BooleanField(default=True)
    push_on_mention = models.BooleanField(default=True)
    push_on_follow = models.BooleanField(default=True)
    push_on_like = models.BooleanField(default=False)
    push_on_boost = models.BooleanField(default=False)
    push_on_accept = models.BooleanField(default=False)
    push_on_moderation = models.BooleanField(default=True)
    push_on_unplaced = models.BooleanField(default=True)
    # The staff's alerts, each offered only to whoever may act on it. One switch
    # each, and it decides both: an alert switched off is neither listed nor
    # pushed, since a moderator who wants a queue's news only on the page opens
    # the queue.
    alert_on_report = models.BooleanField(default=True)
    alert_on_sign_up = models.BooleanField(default=True)
    alert_on_appeal = models.BooleanField(default=True)
    alert_on_held = models.BooleanField(default=True)
    alert_on_joined = models.BooleanField(default=True)
    alert_on_health = models.BooleanField(default=True)
    # Three ways rather than a switch: a server's manager may want every version, or
    # only those that fix a hole, and an e-mail goes with it.
    alert_on_release = models.CharField(
        max_length=10, choices=ReleaseAlerts.choices, default=ReleaseAlerts.ALL
    )
    # Rung by a page left open in a background tab, for the kinds switched on
    # above: a tab in view needs no sound, and a closed one gets the push.
    plays_sound = models.BooleanField(default=True)
    notification_sound = models.CharField(
        max_length=10, choices=NotificationSound.choices, default=NotificationSound.DING
    )

    def __str__(self):
        return f"Profile of {self.user}"

    @property
    def name(self) -> str:
        """What to call this member: the name they chose, or their handle's."""
        return self.display_name or self.user.username

    def update_avatar_from_gravatar(self) -> bool:
        """Point the picture at what the Gravatar profile names. Says whether it could.

        Assigns without writing. The caller is part-way through saving a form,
        and a write here would be a second one — and so a second announcement,
        to every follower, of a change they are about to be told about anyway.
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
    """Tell followers when what they hold a copy of has moved."""
    if created or not settings.ACTIVITYPUB_ENABLED:
        return

    from fedi.services.profiles import FEDERATED_FIELDS, publish_profile_update

    # A save that names the columns it wrote is taken at its word; one that
    # names none could have written any of them.
    if update_fields is not None and not (set(update_fields) & FEDERATED_FIELDS):
        return
    publish_profile_update(instance.user, profile=instance)


@receiver(pre_delete, sender=settings.AUTH_USER_MODEL)
def say_goodbye_for(sender, instance, **kwargs):
    """Tell the servers holding this member's posts that the account is going.

    Here rather than in a view, because there is no view: an erasure is done
    from the admin or from a shell, and this is the one place both pass through.
    Before the cascade rather than after it, because the actor, its followers and
    the key that signs the message are all about to be destroyed — and the
    message itself goes out once the deletion has committed, so that no peer
    acting on it arrives to find the account still standing.

    What is swept up here is what no cascade reaches: a line in somebody else's
    notifications keeps the member's name and picture, and keeps them by address
    rather than by relation.

    The counterpart of :func:`manage_fedi_actor`, which announces the identity
    when it is created.
    """
    from fedi.models import FediActivity
    from fedi.services.farewell import deliver_when_the_account_is_gone, say_goodbye
    from fedi.services.profiles import forget_the_person_behind

    actor = getattr(instance, "fediactor", None)
    if not actor:
        return
    actor_id = actor.actor_id
    if say_goodbye(instance):
        deliver_when_the_account_is_gone(actor_id)
    # Read before the sweep and before the cascade: the likes and boosts a peer
    # left on this member's posts are filed under the note they are about, so
    # the notes have to still be there to name them.
    their_notes = list(
        FediActivity.objects.filter(actor=actor)
        .exclude(object_id="")
        .values_list("object_id", flat=True)
    )
    # Their name and their picture were copied onto every line they raised in
    # somebody else's notifications, onto every reply they wrote under somebody
    # else's post, and onto the follow rows of the people who followed them. No
    # cascade reaches any of it: the column holding them is an address, not a
    # relation. Erasing an account that goes on being shown by name to the
    # people it followed is not erasing it. The same sweep as for a peer whose
    # server says it is gone — see :func:`fedi.services.profiles.forget_the_person_behind`.
    forget_the_person_behind(actor_id, their_notes=their_notes)


def get_or_create_profile(user):
    """Return ``UserProfile`` for ``user``, creating if necessary."""
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile


def language_of(user) -> str:
    """Return the language ``user`` chose to read this server in, or the server's own."""
    profile = getattr(user, "userprofile", None)
    return getattr(profile, "language", "") or settings.LANGUAGE_CODE


class AccountOrigin(models.Model):
    """Where an account was made from and when, kept a year for a judge to ask for.

    French law has a host keep it (décret 2021-1362), and nothing else reads it:
    no page shows it and no admin panel lists it; a superuser reads it from the
    command line on a requisition (``manage.py account_origin``). Not tied to the
    account by a key, so that erasing the account does not erase it before its
    year is up.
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

    The file lives under ``EXPORT_DIR``, outside anything the web server serves;
    its name holds a secret so that two archives never share one. It is deleted
    when the link runs out, and with the account.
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
        """Where the archive is kept, or ``None`` while there is none to name."""
        # Read back from the database, so a name is never trusted to stay inside the directory.
        if not self.file_name or Path(self.file_name).name != self.file_name:
            return None
        return Path(settings.EXPORT_DIR) / self.file_name


@receiver(post_delete, sender=DataExport)
def remove_the_archive(sender, instance, **kwargs):
    """Delete the file with its row, however the row went: expiry, or the account's erasure.

    After the commit, so that a deletion rolled back does not leave a row pointing at nothing.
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
