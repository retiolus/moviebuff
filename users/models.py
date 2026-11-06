from datetime import timedelta

import requests
from django.conf import settings
from django.db import models
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from fedi.audience import visibility_field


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


# How much an applicant may say about why they want to join: a few lines for a
# moderator to read, not a letter.
SIGN_UP_NOTE_MAX = 500
# How long a sign-up nobody answers is kept (see users.services.expire_sign_ups).
SIGN_UP_KEPT_FOR = timedelta(days=30)


class SignUpRequest(models.Model):
    """An account asked for and not made yet, waiting for a moderator.

    Nothing of it exists outside this row — no member, no profile, no actor — so
    an account that is never accepted was never findable from anywhere. The
    password is kept the way Django keeps one, hashed, and becomes the member's
    when the account is made.
    """

    username = models.CharField(_("username"), max_length=150, unique=True)
    email = models.EmailField(_("email address"))
    password = models.CharField(max_length=128)
    note = models.TextField(_("why they want to join"), max_length=SIGN_UP_NOTE_MAX, blank=True)
    # When the applicant agreed to the server's rules and terms, carried to the
    # account once it is made.
    terms_accepted_at = models.DateTimeField(_("agreed to the terms on"), null=True, blank=True)
    created_at = models.DateTimeField(_("asked on"), auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        verbose_name = _("sign-up request")
        verbose_name_plural = _("sign-up requests")

    def __str__(self) -> str:
        return self.username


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
