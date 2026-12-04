from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import urlsplit

import idna
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import models
from django.db.models.functions import Lower
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from fedi.audience import (
    AUDIENCES,
    DIRECT_AUDIENCE,
    FOLLOWERS_AUDIENCE,
    PUBLIC_AUDIENCE,
    Visibility,
    addressees_of,
    audience_of,
    is_listed,
    reach_of,
)
from fedi.hashtags import HASHTAGS_MAX, filed_under
from fedi.utils_remote import _local_host
from moviebuff.languages import language_field
from users.models import HIDDEN_RESTRICTIONS, Restriction


def new_key_pair() -> tuple[str, str]:
    """Return a freshly generated RSA key pair, public then private, as PEM."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return public_pem, private_pem


class FediActor(models.Model):
    user = models.OneToOneField(get_user_model(), on_delete=models.CASCADE)
    actor_id = models.URLField(unique=True)
    inbox_url = models.URLField()
    outbox_url = models.URLField()
    followers_url = models.URLField()
    following_url = models.URLField()
    public_key_pem = models.TextField(blank=True)
    private_key_pem = models.TextField(blank=True)
    discoverable = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.actor_id

    def save(self, *args, **kwargs):
        if not self.public_key_pem or not self.private_key_pem:
            self.public_key_pem, self.private_key_pem = new_key_pair()
        super().save(*args, **kwargs)


class FediInstanceActor(models.Model):
    """This server itself, as an actor that is nobody's account.

    Signs fetches made for no member, as peers answering only signed requests need; one row.
    """

    public_key_pem = models.TextField()
    private_key_pem = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]

    def __str__(self) -> str:
        return self.actor_id

    def save(self, *args, **kwargs):
        if not self.public_key_pem or not self.private_key_pem:
            self.public_key_pem, self.private_key_pem = new_key_pair()
        super().save(*args, **kwargs)

    @property
    def actor_id(self) -> str:
        return settings.ACTIVITYPUB_DOMAIN.rstrip("/") + reverse("instance_actor")

    @staticmethod
    def username() -> str:
        """Return the name it answers to in WebFinger, which no member may take: the domain."""
        return _local_host()

    @classmethod
    def current(cls) -> FediInstanceActor:
        """Return the one row, writing it — and its key — the first time it is wanted."""
        actor, _ = cls.objects.get_or_create(pk=1)
        return actor


class FediFollower(models.Model):
    PENDING = "pending"
    ACCEPTED = "accepted"
    BLOCKED = "blocked"
    STATE_CHOICES = [
        (PENDING, "Pending"),
        (ACCEPTED, "Accepted"),
        (BLOCKED, "Blocked"),
    ]

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="followers")
    remote_actor_id = models.URLField()
    # The Follow as its sender spelled it: a later Accept or Reject must name that exact activity.
    follow_ap_id = models.URLField(max_length=500, blank=True, default="", db_default="")
    inbox = models.URLField()
    shared_inbox = models.URLField(blank=True)
    display_name = models.CharField(max_length=255, blank=True)
    avatar_url = models.URLField(blank=True)
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=PENDING)
    last_http_status = models.IntegerField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            # An account follows another once: two requests landing together would write two rows,
            # double every delivery, and make the next ``get_or_create`` raise on two matches.
            models.UniqueConstraint(
                fields=["actor", "remote_actor_id"], name="fedi_follower_unique_per_actor"
            ),
        ]

    def __str__(self):
        return f"{self.remote_actor_id} ({self.state})"


class FediFollowing(models.Model):
    PENDING = "pending"
    ACCEPTED = "accepted"
    STATE_CHOICES = [
        (PENDING, "Pending"),
        (ACCEPTED, "Accepted"),
    ]

    # Why a request has not arrived, as a word the page can translate.
    NO_SUCH_ACCOUNT = "no_such_account"
    SERVER_SILENT = "server_silent"
    SERVER_REFUSED = "server_refused"
    DELIVERY_STOPPED = "delivery_stopped"

    # A reason also says whether anything further will happen about it, so the page never promises a
    # retry that will not come.
    GAVE_UP = "gave_up:"

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="following")
    remote_actor_id = models.URLField()
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=PENDING)
    # ActivityPub §6.10: an Undo must reference the original Follow id.
    follow_ap_id = models.URLField(blank=True)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            # A yes or a no, not a count: two clicks landing together would send a second Follow
            # with its own id, and the Undo of a later unfollow would name only one.
            models.UniqueConstraint(
                fields=["actor", "remote_actor_id"], name="fedi_following_unique_per_target"
            ),
        ]

    def __str__(self):
        return f"{self.remote_actor_id} ({self.state})"


# The longest note IRI stored: a column can be indexed, a JSON document cannot; longer ones are kept
# short.
NOTE_ID_MAX = 500


def note_spellings(address) -> list[str]:
    """Return the ways a note's address may be stored: as written, normalized, with its slash."""
    from fedi.utils import address_in

    bare = address_in(address)
    if not bare:
        return []
    return list(dict.fromkeys(value[:NOTE_ID_MAX] for value in (address, bare, f"{bare}/")))


def note_id_of(payload) -> str:
    """Return the IRI of the note an activity is about.

    Normalized like every table (NeoDB ids end with ``/``); the wire reads the payload's spelling.
    """
    from fedi.utils import normalize_ap_id

    obj = payload.get("object") if isinstance(payload, dict) else None
    if isinstance(obj, dict):
        found = obj.get("id")
    elif isinstance(obj, str):
        found = obj
    else:
        found = None
    return normalize_ap_id(found)[:NOTE_ID_MAX] if isinstance(found, str) else ""


def settle_topic(row, obj) -> None:
    """Fill ``answers``, ``about_a_title`` and an answer's title on an activity being saved."""
    from fedi.answers import answered_id
    from fedi.services.topic import lists_a_title, names_a_title, thread_topic

    obj = obj if isinstance(obj, dict) else {}
    row.answers = answered_id(obj)[:NOTE_ID_MAX]
    about, movie_id, show_id = thread_topic(row.answers)
    if not (row.movie_id or row.show_id):
        # An answer is filed under what it answers, and kept from whoever that title is.
        row.movie_id, row.show_id = movie_id, show_id
    # A peer's post filed under one of our titles is about it, whatever its payload spells.
    filed = bool(row.movie_id or row.show_id)
    row.about_a_title = filed or about or names_a_title(obj) or lists_a_title(row, obj)


def carry_topic_down(row, was_about: bool) -> None:
    """Tell the answers already held under a post just found about a title what it is about."""
    if row.about_a_title and not was_about and row.type in ("Create", "Update"):
        from fedi.services.topic import spread_to_answers

        spread_to_answers(row.object_id, movie_id=row.movie_id, show_id=row.show_id)


class FediActivity(models.Model):
    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="activities")
    ap_id = models.URLField(unique=True)
    type = models.CharField(max_length=50)
    payload = models.JSONField()
    object_id = models.CharField(max_length=NOTE_ID_MAX, blank=True, default="", db_index=True)
    # Which shelf the note puts its subject on, worked out as it goes out; avoids reading every
    # payload.
    action = models.CharField(max_length=20, blank=True, default="")
    visibility = models.CharField(max_length=20, default="public")
    # A record of something long ago, not an announcement: served, never delivered or in a timeline
    # (:mod:`fedi.services.entry_notes`). Not a visibility: that would hide it from the outbox.
    backfilled = models.BooleanField(default=False)
    # The day an import's source said the record was made (``viewing_dates.recorded_on``).
    recorded_at = models.DateTimeField(null=True, blank=True)
    # Where a backfilled note stands on its author's Activity tab: the day seen, else
    # ``recorded_at``. ``None`` stands at ``created_at``.
    stands_at = models.DateTimeField(null=True, blank=True)
    # What the note answers and whether it is about a title, as ``FediRemoteActivity`` carries.
    answers = models.CharField(
        max_length=NOTE_ID_MAX, blank=True, default="", db_default="", db_index=True
    )
    about_a_title = models.BooleanField(default=False, db_default=False)
    # The title the note is about, filed as ``FediRemoteActivity`` files it.
    movie = models.ForeignKey(
        "movies.Movie",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="local_entries",
    )
    show = models.ForeignKey(
        "tv.TvShow",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="local_entries",
    )
    # What ``/tags/<word>`` reads; spelling in ``fedi.services.notes.filed_under``.
    hashtags = models.CharField(max_length=HASHTAGS_MAX, blank=True, default="", db_default="")
    # Addressed narrower than its entry by a cap: its author's limit, or an adult title. An edit
    # keeps it so after a limit lifts.
    narrowed_by_limit = models.BooleanField(default=False, db_default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["actor", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.type} {self.ap_id}"

    def save(self, *args, **kwargs):
        from fedi.cards import note_action, note_seen_at
        from fedi.shelves import title_named_by

        self.object_id = note_id_of(self.payload)
        obj = self.payload.get("object") if isinstance(self.payload, dict) else None
        self.action = note_action(obj) if isinstance(obj, dict) else ""
        seen = note_seen_at(obj) if isinstance(obj, dict) else None
        self.stands_at = (seen or self.recorded_at) if self.backfilled else None
        self.movie, self.show = title_named_by(obj) if isinstance(obj, dict) else (None, None)
        was_about = self.about_a_title and not self._state.adding
        settle_topic(self, obj)
        self.hashtags = filed_under(obj)
        fields = kwargs.get("update_fields")
        # An edit rewrites the payload in place and says which columns it touched.
        if fields is not None and "payload" in fields:
            kwargs["update_fields"] = [
                *fields,
                "object_id",
                "action",
                "stands_at",
                "movie",
                "show",
                "answers",
                "about_a_title",
                "hashtags",
            ]
        super().save(*args, **kwargs)
        carry_topic_down(self, was_about)


class FediDelivery(models.Model):
    QUEUED = "queued"
    SENT = "sent"
    FAILED = "failed"
    STATUS_CHOICES = [
        (QUEUED, "Queued"),
        (SENT, "Sent"),
        (FAILED, "Failed"),
    ]

    activity = models.ForeignKey(FediActivity, on_delete=models.CASCADE, related_name="deliveries")
    follower = models.ForeignKey(FediFollower, on_delete=models.CASCADE, related_name="deliveries")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=QUEUED)
    last_http_status = models.IntegerField(null=True, blank=True)
    retry_count = models.PositiveIntegerField(default=0)
    next_backoff_s = models.PositiveIntegerField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            # One row per pair: a second send's result went onto the first row, left ``queued``.
            models.UniqueConstraint(
                fields=["activity", "follower"], name="fedi_delivery_unique_per_follower"
            ),
        ]

    def __str__(self):
        return f"{self.status} delivery of activity {self.activity_id}"


class FediReach(models.Model):
    """An activity of ours that a remote server is known to hold.

    Whether a send ever landed picks the next verb: Mastodon ignores a ``Create`` of a held post.
    """

    activity = models.ForeignKey(FediActivity, on_delete=models.CASCADE, related_name="reaches")
    # Per server: Mastodon and Takahē keep one copy whichever account it was for.
    server = models.CharField(max_length=253)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["activity", "server"], name="fedi_reach_unique_per_server"
            ),
        ]

    def __str__(self):
        return f"activity {self.activity_id} held by {self.server}"


class FediFarewell(models.Model):
    """A ``Delete`` of an actor, signed before the account went, waiting to be posted.

    No foreign key (the cascade destroys the key); given up past the signed ``Date`` window.
    """

    # The address as it was, not a relation: the row it would point at is gone.
    actor_id = models.URLField()
    inbox = models.URLField(max_length=500)
    # The JSON exactly as signed: re-serializing changes the bytes the digest covers.
    body = models.TextField()
    headers = models.JSONField(default=dict, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    # When last posted or handed to a worker by the sweep: tells a live retry chain from a lost
    # task.
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_http_status = models.IntegerField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            # One farewell per inbox per actor: servers sharing an inbox are told once.
            models.UniqueConstraint(
                fields=["actor_id", "inbox"], name="fedi_farewell_unique_per_inbox"
            ),
        ]

    def __str__(self):
        return f"Farewell for {self.actor_id} to {self.inbox}"


class FediErasedAccount(models.Model):
    """The name of an account erased here, whose address answers ``410`` to other servers."""

    username = models.CharField(max_length=150)
    erased_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["username"]
        constraints = [
            # Names are matched whatever their case, as members are.
            models.UniqueConstraint(Lower("username"), name="fedi_erased_account_unique_name"),
        ]

    def __str__(self):
        return self.username


def was_erased(username: str) -> bool:
    """Whether an account by that name, in any case, was erased here."""
    return FediErasedAccount.objects.filter(username__iexact=username).exists()


class FediAddressedInbox(models.Model):
    """An inbox known to hold something of one of our accounts, outside its followers'.

    Remembered when learnt: a farewell must be signed before the key goes.
    """

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="addressed_inboxes")
    inbox = models.URLField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["actor", "inbox"], name="fedi_addressed_inbox_unique_per_actor"
            ),
        ]

    def __str__(self):
        return f"{self.actor_id} posted to {self.inbox}"


class FediInboxActivity(models.Model):
    """Inbound ActivityPub message awaiting processing."""

    RECEIVED = "received"
    PROCESSED = "processed"
    FAILED = "failed"
    # Verified, then kept back for the moderators: a stranger's mention that looks like spam
    # (``fedi.services.spam``).
    HELD = "held"
    REJECTED = "rejected"
    STATUS_CHOICES = [
        (RECEIVED, "Received"),
        (PROCESSED, "Processed"),
        (FAILED, "Failed"),
        (HELD, "Held"),
        (REJECTED, "Rejected"),
    ]

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="inbox_activities")
    body = models.TextField()
    headers = models.JSONField(default=dict, blank=True)
    method = models.CharField(max_length=10, default="POST")
    path = models.CharField(max_length=500, default="")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=RECEIVED)
    retry_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    # Why it was held (codes), and the verified sender's actor document, which releasing needs.
    held_reasons = models.JSONField(default=list, blank=True)
    held_actor = models.JSONField(default=dict, blank=True)
    # The held note and the verified sender, spelled the one way: a body is the sender's words, too
    # many to read.
    held_note_id = models.CharField(max_length=NOTE_ID_MAX, blank=True, default="", db_default="")
    held_sender = models.CharField(max_length=NOTE_ID_MAX, blank=True, default="", db_default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "-created_at"]),
            models.Index(
                fields=["held_sender", "held_note_id", "status"], name="fedi_inbox_held_note_idx"
            ),
        ]

    def __str__(self):
        return f"{self.method} {self.path} ({self.status})"


class FediRemoteActor(models.Model):
    """Remote ActivityPub actor."""

    id = models.URLField(primary_key=True)
    username = models.CharField(max_length=255)
    display_name = models.CharField(max_length=255, blank=True)
    avatar_url = models.URLField(blank=True)
    # Remote HTML, never rendered raw: sanitized on the way out.
    summary = models.TextField(blank=True)
    profile_url = models.URLField(blank=True)
    is_moviebuff = models.BooleanField(default=False)
    # Whether the server keeps a catalogue of works as this one does (NeoDB and siblings, via the
    # ``neodb`` NodeInfo protocol).
    is_catalogue = models.BooleanField(default=False)
    # Whether the account answers each follow itself (``manuallyApprovesFollowers``): following
    # reads as asking.
    approves_followers = models.BooleanField(default=False, db_default=False)
    # When the outbox was last read, unlike ``updated_at`` which moves on every profile view.
    last_synced_at = models.DateTimeField(null=True, blank=True)
    # How far down the outbox the history read has got, and whether it reached the bottom.
    outbox_cursor = models.URLField(max_length=500, blank=True, default="")
    outbox_complete = models.BooleanField(default=False)
    host = models.CharField(max_length=255, db_index=True)
    # The server the account is on, spelled one way (:func:`server_of`): what a domain block is
    # looked up by.
    server = models.CharField(max_length=253, blank=True, default="", db_default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["username", "host"]
        # Asked by equality only: a plain index, not the pattern one a db_index CharField gets on
        # PostgreSQL.
        indexes = [models.Index(fields=["server"])]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"@{self.username}@{self.host}"

    def save(self, *args, **kwargs):
        self.server = server_of(self.id)
        fields = kwargs.get("update_fields")
        if fields is not None:
            kwargs["update_fields"] = [*fields, "server"]
        super().save(*args, **kwargs)

    @property
    def publishes_entries(self) -> bool:
        """Whether this account's posts are entries this server can read.

        Decides a page here or a card pointing at its own server.
        """
        return self.is_moviebuff or self.is_catalogue


class FediRemoteKey(models.Model):
    """A key a peer signs with, kept so a signed request is checked without asking.

    Filed under the ``keyId`` the signature names, which may be an address of its own.
    """

    key_id = models.URLField(max_length=500, unique=True)
    owner = models.URLField(max_length=500, db_index=True)
    public_key_pem = models.TextField()
    learned_at = models.DateTimeField()

    class Meta:
        ordering = ["key_id"]

    def __str__(self) -> str:
        return self.key_id


class FediRemoteActivity(models.Model):
    """Activity received from a followed remote actor.

    Keyed on the activity: an edit is stored beside the one it supersedes.
    """

    remote_actor = models.ForeignKey(
        FediRemoteActor, on_delete=models.CASCADE, related_name="activities"
    )
    ap_id = models.URLField(unique=True)
    type = models.CharField(max_length=50)
    payload = models.JSONField()
    object_id = models.CharField(max_length=NOTE_ID_MAX, blank=True, default="", db_index=True)
    # What the note records, worked out on arrival: reading every payload to count each kind would
    # be too slow.
    action = models.CharField(max_length=20, blank=True, default="")
    # The title the entry is about, filed as the note arrives (``fedi.services.remote_sync``): a
    # shelf must not open one payload per entry.
    movie = models.ForeignKey(
        "movies.Movie",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="remote_entries",
    )
    show = models.ForeignKey(
        "tv.TvShow",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="remote_entries",
    )
    # When the entry stands in time: the day seen, else the day posted; the day it reached us only
    # when neither.
    marked_at = models.DateTimeField(null=True, blank=True)
    rating = models.FloatField(null=True, blank=True)
    # The post this note answers, spelled as ``object_id``, so a post arriving after its answers
    # finds them.
    answers = models.CharField(
        max_length=NOTE_ID_MAX, blank=True, default="", db_default="", db_index=True
    )
    # Whether the note is about a film or series (``fedi.services.topic``), or answers, however far
    # up, a post that is: what every server's feed keeps.
    about_a_title = models.BooleanField(default=False, db_default=False)
    hashtags = models.CharField(max_length=HASHTAGS_MAX, blank=True, default="", db_default="")
    # Whether its author put it on public timelines (:mod:`fedi.audience`); a held-for-followers
    # post is read by them only.
    listed = models.BooleanField(default=False, db_default=False)
    # Who it was written for (:mod:`fedi.audience`): who may read it outside a feed.
    audience = models.CharField(
        max_length=10,
        choices=[(value, value) for value in AUDIENCES],
        default=DIRECT_AUDIENCE,
        db_default=DIRECT_AUDIENCE,
    )
    # Every address it names, space-framed (see ``FediReply.addressees``): finds direct posts to a
    # reader in SQL.
    addressees = models.TextField(blank=True, default="", db_default="")
    # When the note says it was written (``created_at`` is arrival; outbox walks run newest first).
    # Never later than the row landed.
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["remote_actor", "-created_at"]),
            models.Index(fields=["remote_actor", "-published_at"]),
        ]

    def __str__(self):
        return f"{self.type} {self.ap_id}"

    def save(self, *args, **kwargs):
        # Imported here, not at module scope: what reads a note imports what stores one.
        from fedi.cards import note_action, note_moment, note_published, note_rating
        from fedi.shelves import title_named_by

        self.object_id = note_id_of(self.payload)
        obj = self.payload.get("object") if isinstance(self.payload, dict) else None
        obj = obj if isinstance(obj, dict) else {}
        self.action = note_action(obj) if obj else ""
        self.marked_at = note_moment(obj) if obj else None
        self.rating = note_rating(obj) if obj else None
        # ``created_at`` is unreadable on an insert, so the current time is the ceiling.
        self.published_at = note_published(obj, timezone.now()) if obj else None
        # What the payload names and this server holds; an unseen title is filed by the ingestion
        # that fetches it.
        self.movie, self.show = title_named_by(obj) if obj else (None, None)
        was_about = self.about_a_title and not self._state.adding
        settle_topic(self, obj)
        self.hashtags = filed_under(obj)
        self.listed = is_listed(self.payload)
        self.audience = audience_of(self.payload)
        self.addressees = addressees_of(self.payload)
        fields = kwargs.get("update_fields")
        if fields is not None and "payload" in fields:
            kwargs["update_fields"] = [
                *fields,
                "object_id",
                "action",
                "marked_at",
                "published_at",
                "rating",
                "movie",
                "show",
                "answers",
                "about_a_title",
                "hashtags",
                "listed",
                "audience",
                "addressees",
            ]
        super().save(*args, **kwargs)
        carry_topic_down(self, was_about)


class FediBoost(models.Model):
    """A post a followed account passed on, written by somebody else.

    Keyed on the ``Announce``, which an ``Undo`` names (ActivityPub §7.12).
    """

    ap_id = models.URLField(unique=True)
    booster = models.ForeignKey(FediRemoteActor, on_delete=models.CASCADE, related_name="boosts")
    activity = models.ForeignKey(
        FediRemoteActivity, on_delete=models.CASCADE, related_name="boosts"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["booster", "-created_at"]),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"Announce<{self.ap_id}> → {self.activity_id}"


class FediRemoteReview(models.Model):
    """A viewing a peer published, filed under the movie it is about.

    Keyed on the Note's object id: an edit's ``Update`` replaces the row (§6.3).
    """

    ap_id = models.URLField(unique=True)
    remote_actor = models.ForeignKey(
        FediRemoteActor, on_delete=models.CASCADE, related_name="reviews"
    )
    movie = models.ForeignKey(
        "movies.Movie", on_delete=models.CASCADE, related_name="remote_reviews"
    )
    rating = models.FloatField(null=True, blank=True)
    review = models.TextField(blank=True)
    language = language_field()
    # The ``summary`` warning as plain text: the words are folded behind it wherever drawn.
    warning = models.TextField(blank=True, default="", db_default="")
    watched_date = models.DateField(null=True, blank=True)
    published = models.DateTimeField(null=True, blank=True)
    url = models.URLField(blank=True)
    # Who the note was written for (:mod:`fedi.audience`); only a public one shows on a title's page
    # or counts in its average.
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
        indexes = [models.Index(fields=["movie", "-published"])]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(rating__isnull=True)
                | models.Q(rating__gte=0.0, rating__lte=5.0),
                name="remote_review_rating_range",
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"RemoteReview<{self.ap_id}>"


class FediRemoteList(models.Model):
    """A list a peer published, read off the post that carries it.

    Keyed on the post, as NeoDB's copies are: Delete, Like and report name the post.
    """

    remote_actor = models.ForeignKey(
        FediRemoteActor, on_delete=models.CASCADE, related_name="lists"
    )
    note_id = models.CharField(max_length=NOTE_ID_MAX, unique=True)
    list_id = models.CharField(max_length=NOTE_ID_MAX)
    # The list's address as its server minted it, what a page links to; never the envelope's
    # ``href``, which a peer could point anywhere.
    href = models.URLField(max_length=NOTE_ID_MAX)
    name = models.CharField(max_length=255, blank=True, default="")
    description = models.TextField(blank=True, default="")
    # The ``summary`` warning as plain text: the name and description are folded behind it.
    warning = models.TextField(blank=True, default="", db_default="")
    audience = models.CharField(
        max_length=10,
        choices=[(value, value) for value in AUDIENCES],
        default=DIRECT_AUDIENCE,
    )
    listed = models.BooleanField(default=False)
    addressees = models.TextField(blank=True, default="")
    published = models.DateTimeField()
    updated = models.DateTimeField()
    total = models.PositiveIntegerField(default=0)
    items_url = models.URLField(max_length=NOTE_ID_MAX, blank=True, default="")
    # The ``updated`` of the envelope whose titles the items are; behind ``updated`` while a walk is
    # owed.
    items_updated = models.DateTimeField(null=True, blank=True)
    items_tries = models.PositiveSmallIntegerField(default=0)
    # Whether the last read of its titles stopped at a cap: tells a cut-short list from one with
    # unreadable titles.
    items_capped = models.BooleanField(default=False, db_default=False)
    # When its titles next need a walk or look-up; while a read holds it, when the hold ends. Empty
    # when nothing is owed.
    read_after = models.DateTimeField(null=True, blank=True, db_index=True)
    # When the hold of the read queued or running ends, which ``read_after`` cannot tell from one
    # set for later.
    read_held_until = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["remote_actor", "list_id"], name="fedi_remote_list_once"
            ),
        ]

    def __str__(self) -> str:
        return self.name or self.list_id

    def get_absolute_url(self) -> str:
        return reverse(
            "remote_list", args=[self.remote_actor.host, self.remote_actor.username, self.pk]
        )

    @property
    def visibility(self) -> str:
        """Who may read it, in the four degrees a list of ours is labelled with."""
        return reach_of(self.audience, listed=self.listed)


class ListItemUnmatched(models.TextChoices):
    """Why a work on a peer's list is not shown here."""

    OTHER = "other"
    UNREADABLE = "unreadable"


class FediRemoteListItem(models.Model):
    """One work on a peer's list, in the peer's order, filed under ours once it is known.

    Pending while it names no work and is not ``unmatched``.
    """

    list = models.ForeignKey(FediRemoteList, on_delete=models.CASCADE, related_name="items")
    position = models.PositiveIntegerField()
    work_url = models.URLField(max_length=NOTE_ID_MAX)
    note = models.TextField(blank=True, default="")
    movie = models.ForeignKey(
        "movies.Movie",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="remote_list_items",
    )
    show = models.ForeignKey(
        "tv.TvShow",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="remote_list_items",
    )
    unmatched = models.CharField(
        max_length=12, choices=ListItemUnmatched.choices, blank=True, default=""
    )
    tries = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["position", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["list", "position"], name="fedi_remote_list_item_place"
            ),
            models.UniqueConstraint(fields=["list", "work_url"], name="fedi_remote_list_item_once"),
            models.CheckConstraint(
                condition=~models.Q(movie__isnull=False, show__isnull=False),
                name="fedi_remote_list_item_one_work",
            ),
            models.CheckConstraint(
                condition=models.Q(unmatched__in=["", *ListItemUnmatched.values]),
                name="fedi_remote_list_item_known_unmatched",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.work_url} on {self.list}"


class FediRemoteState(models.Model):
    """Durable state for remote ActivityPub entities."""

    ACTOR = "actor"
    NOTE = "note"
    REPLY = "reply"
    KIND_CHOICES = [
        (ACTOR, "Actor"),
        (NOTE, "Note"),
        (REPLY, "Reply"),
    ]

    ap_id = models.URLField()
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    etag = models.CharField(max_length=255, blank=True)
    last_modified = models.CharField(max_length=255, blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    error_count = models.PositiveIntegerField(default=0)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    content_fingerprint = models.CharField(max_length=64, blank=True)
    stale_ttl_seconds = models.PositiveIntegerField(default=0)
    # A copy read as a member and refused to them: since when, how many times (one a day at most),
    # when last.
    refused_since = models.DateTimeField(null=True, blank=True)
    refusals = models.PositiveSmallIntegerField(default=0, db_default=0)
    last_refused_at = models.DateTimeField(null=True, blank=True)
    host = models.CharField(max_length=255, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["ap_id", "kind"], name="uniq_remote_state"),
        ]
        indexes = [
            models.Index(fields=["host", "kind", "next_retry_at", "-last_checked_at"]),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"RemoteState<{self.kind}:{self.ap_id}>"


class FediReplyQuerySet(models.QuerySet):
    def answering_ours(self):
        """The answers to a post of this server's, or to an answer one of its accounts wrote."""
        return self.filter(
            models.Q(parent_reply__isnull=True, parent__isnull=False)
            | models.Q(parent_reply__author_actor_id__in=FediActor.objects.values("actor_id"))
        )

    def readable_by(self, actor=None, *, removed_too=False):
        """The answers ``actor`` may read, everyone's when there is no actor.

        A removed answer shows only with ``removed_too``.
        """
        readable = models.Q(audience=PUBLIC_AUDIENCE)
        if actor is not None:
            followed = FediFollowing.objects.filter(
                actor=actor, state=FediFollowing.ACCEPTED
            ).values("remote_actor_id")
            readable |= (
                models.Q(author_actor_id=actor.actor_id)
                | models.Q(addressees__contains=f" {actor.actor_id} ")
                | models.Q(audience=FOLLOWERS_AUDIENCE, author_actor_id__in=followed)
            )
            readable_here = self.filter(readable).exclude(out_of_sight(actor, "author_actor_id"))
        else:
            readable_here = self.filter(readable)
        readable_here = readable_here.exclude(apart_from_the_thread())
        if not removed_too:
            readable_here = readable_here.exclude(
                ap_id__in=FediRemovedPost.objects.values("note_id")
            )
        blocked = off_the_blocked_domains(actor, "author_actor_id")
        return readable_here if blocked is None else readable_here.exclude(blocked)


class FediReply(models.Model):
    """A peer's answer to one of our notes."""

    parent = models.ForeignKey(
        "fedi.FediActivity",
        on_delete=models.CASCADE,
        related_name="replies",
        null=True,
        blank=True,
    )
    parent_note_id = models.URLField(db_index=True)
    ap_id = models.URLField(unique=True)

    parent_reply = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        related_name="children",
        null=True,
        blank=True,
        db_index=True,
    )
    parent_reply_ap_id = models.URLField(blank=True)
    depth = models.PositiveSmallIntegerField(default=1)  # 1 = answers the local note

    author_actor_id = models.URLField()
    # Read off the author's address, as :attr:`FediRemoteActor.server` is.
    author_server = models.CharField(max_length=253, blank=True, default="", db_default="")
    author_display_name = models.CharField(max_length=255, blank=True)
    author_username = models.CharField(max_length=255, blank=True)
    author_avatar_url = models.URLField(blank=True)
    author_profile_url = models.URLField(blank=True)

    content_html = models.TextField(blank=True)
    # Labelled by its author here or by the peer it came from.
    language = language_field()
    in_reply_to = models.URLField(blank=True)
    # ``conversation`` may be a tag URN or any string: a ``CharField`` avoids the strict URL
    # validation that broke admin edits.
    conversation = models.CharField(max_length=200, blank=True)

    published = models.DateTimeField()

    updated_remote = models.DateTimeField(null=True, blank=True)
    edit_count = models.PositiveIntegerField(default=0)
    raw_last_update = models.JSONField(default=dict, blank=True)

    deleted_at = models.DateTimeField(null=True, blank=True)

    raw = models.JSONField(default=dict, blank=True)

    # Who it was written for, read off ``raw`` (:mod:`fedi.audience`), and every address it names,
    # space-framed so one is found without matching a longer one.
    audience = models.CharField(
        max_length=10,
        choices=[(value, value) for value in AUDIENCES],
        default=DIRECT_AUDIENCE,
        db_default=DIRECT_AUDIENCE,
    )
    addressees = models.TextField(blank=True, default="", db_default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = FediReplyQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(fields=["published"]),
            models.Index(fields=["author_server"]),
            # Read on every page with a reply box, for the language a member's next answer is in.
            models.Index(fields=["author_actor_id", "-published"]),
        ]

    def __str__(self):
        return f"Reply<{self.ap_id}> → {self.parent_note_id}"

    def save(self, *args, **kwargs):
        # Settled here, where every path that stores an answer passes: inbox, outbox walk, and our
        # own answers.
        note = {"type": "Create", "object": self.raw if isinstance(self.raw, dict) else {}}
        self.audience = audience_of(note)
        self.addressees = addressees_of(note)
        self.author_server = server_of(self.author_actor_id)
        fields = kwargs.get("update_fields")
        if fields is not None and "raw" in fields:
            kwargs["update_fields"] = [*fields, "audience", "addressees"]
        if fields is not None and "author_actor_id" in fields:
            kwargs["update_fields"] = [*kwargs["update_fields"], "author_server"]
        super().save(*args, **kwargs)


class FediLike(models.Model):
    """Remote :class:`Like` on a local Note (ActivityStreams "Like")."""

    parent_note_id = models.URLField(db_index=True)
    ap_id = models.URLField(unique=True)
    actor_id = models.URLField()
    raw = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):  # pragma: no cover - trivial
        return f"Like<{self.ap_id}> → {self.parent_note_id}"


class FediShare(models.Model):
    """Remote :class:`Announce` on a local Note (ActivityStreams "Announce")."""

    parent_note_id = models.URLField(db_index=True)
    ap_id = models.URLField(unique=True)
    actor_id = models.URLField()
    raw = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):  # pragma: no cover - trivial
        return f"Share<{self.ap_id}> → {self.parent_note_id}"


class FediBlock(models.Model):
    """A peer who has blocked one of this server's accounts (ActivityPub §7.5).

    Only that direction; the follow is cut both ways and the row stays.
    """

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="blocked_by")
    remote_actor_id = models.URLField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["actor", "remote_actor_id"], name="uniq_block_of_actor"
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"Block<{self.remote_actor_id} → {self.actor_id}>"


class FediBlocking(models.Model):
    """An account one of ours has blocked, on this server or another (ActivityPub §7.5).

    The other direction from :class:`FediBlock`; a peer is told, so it keeps our posts from them.
    """

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="blocks")
    remote_actor_id = models.URLField()
    # The Undo that lifts it names this Block (§6.10). Empty for an account of this server: nothing
    # is sent.
    block_ap_id = models.URLField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["actor", "remote_actor_id"], name="uniq_blocking_of_actor"
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"Blocking<{self.actor_id} → {self.remote_actor_id}>"


class FediMute(models.Model):
    """An account one of ours stops hearing from, without its knowing.

    Nothing leaves this server and nothing is cut; no notification is raised.
    """

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="mutes")
    remote_actor_id = models.URLField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["actor", "remote_actor_id"], name="uniq_mute_of_actor"),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"Mute<{self.actor_id} → {self.remote_actor_id}>"


class FediDomainBlock(models.Model):
    """A whole server this one stops dealing with, keeps at a distance, or takes no report from.

    Subdomains go with it. Limited: off strangers' feeds, its follows are requests to answer.
    """

    class Severity(models.TextChoices):
        SUSPEND = "suspend", _("Suspend")
        LIMIT = "limit", _("Limit")
        NOOP = "noop", pgettext_lazy("domain block severity", "Neither")

    domain = models.CharField(max_length=253, unique=True)
    severity = models.CharField(max_length=10, choices=Severity.choices)
    reason = models.TextField(blank=True)
    public_comment = models.TextField(blank=True)
    # Shown half hidden on the About page, so that naming a kept-away server does not point
    # everybody to it.
    obfuscate = models.BooleanField(default=False)
    reject_reports = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["domain"]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(severity="noop") | models.Q(reject_reports=True),
                name="fedi_domain_block_does_something",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.domain} ({self.severity})"

    @property
    def public_domain(self) -> str:
        """The name as the About page writes it: whole, or its middle hidden, Mastodon's way."""
        if not self.obfuscate:
            return self.domain
        length = len(self.domain)
        shown = length // 4
        return "".join(
            "*" if shown < i < length - shown and letter != "." else letter
            for i, letter in enumerate(self.domain)
        )


class FediServer(models.Model):
    """What this server knows of another one: when it was seen, what it runs, whether it answers.

    Deliveries stop after failures on enough distinct days, and resume when it answers.
    """

    host = models.CharField(max_length=253, unique=True)
    first_seen_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    software = models.CharField(max_length=64, blank=True)
    version = models.CharField(max_length=64, blank=True)
    software_read_at = models.DateTimeField(null=True, blank=True)
    # The days (``YYYY-MM-DD``) a delivery failed since the last one that went through.
    failure_days = models.JSONField(default=list, blank=True)
    delivery_paused_at = models.DateTimeField(null=True, blank=True)
    paused_by_hand = models.BooleanField(default=False)
    purged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["host"]
        indexes = [models.Index(fields=["delivery_paused_at"])]

    def __str__(self) -> str:
        return self.host

    @property
    def delivery_paused(self) -> bool:
        return self.delivery_paused_at is not None


class FediAccountBlock(models.Model):
    """One account of another server this one stops dealing with, or keeps at a distance.

    A domain block for one account; keyed by address, as a purge deletes the row.
    """

    class Severity(models.TextChoices):
        SUSPEND = "suspend", _("Suspend")
        LIMIT = "limit", _("Limit")

    actor_id = models.URLField(max_length=500, unique=True)
    handle = models.CharField(max_length=255, blank=True)
    severity = models.CharField(max_length=10, choices=Severity.choices)
    reason = models.TextField(blank=True)
    purged_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-pk"]

    def __str__(self) -> str:
        return f"{self.handle or self.actor_id} ({self.severity})"


class FediRemovedPost(models.Model):
    """A post or answer of another server's account, put out of sight by a moderator.

    Kept beside the post, as a new delivery or thread walk rewrites its row; nothing is sent.
    """

    note_id = models.CharField(max_length=NOTE_ID_MAX, unique=True)
    author_id = models.URLField(max_length=500, db_index=True)
    removed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-removed_at", "-pk"]

    def __str__(self) -> str:
        return self.note_id


DOMAIN_BLOCKS_KEY = "fedi:domain-blocks"
SERVERS_KEPT_KEY = "fedi:servers-kept"
ACCOUNT_BLOCKS_KEY = "fedi:account-blocks"
REPORTS_REFUSED_KEY = "fedi:reports-refused"
# Bounds how long a stale copy can be served.
DOMAIN_BLOCKS_TTL = 60


# What IDNA reads as a full stop besides ASCII's (UTS #46).
IDNA_STOPS = ("\u3002", "\uff0e", "\uff61")


def host_name(host: str) -> str:
    """Spell a server's name the one way the block list does.

    Lower case, no trailing dot, ASCII by IDNA 2008 (UTS #46), label by label.
    """
    host = (host or "").strip()
    try:
        host = idna.uts46_remap(host, std3_rules=False, transitional=False)
    except idna.IDNAError:
        host = host.lower()
        for stop in IDNA_STOPS:
            host = host.replace(stop, ".")
    return ".".join(_ascii_label(label) for label in host.split(".")).rstrip(".")


def _ascii_label(label: str) -> str:
    try:
        return idna.encode(label).decode("ascii") if label else label
    except idna.IDNAError:
        return label


def server_of(address: str) -> str:
    """Return the name of the server an address is on, spelled by :func:`host_name`."""
    try:
        host = urlsplit(address or "").hostname
    except ValueError:
        return ""
    return host_name(host or "")


def domains_kept_away() -> dict[str, str]:
    """Map every domain a block keeps away to how far."""
    return dict(
        FediDomainBlock.objects.exclude(severity=FediDomainBlock.Severity.NOOP).values_list(
            "domain", "severity"
        )
    )


def domain_blocks() -> dict[str, str]:
    """Map every blocked domain to how far it is kept, read once and held in the cache.

    Asked on every feed, delivery and fetch; a change forgets it (:func:`forget_domain_blocks`).
    """
    known = cache.get(DOMAIN_BLOCKS_KEY)
    if known is None:
        known = domains_kept_away()
        cache.set(DOMAIN_BLOCKS_KEY, known, DOMAIN_BLOCKS_TTL)
    return known


def domains_refusing_reports() -> frozenset[str]:
    """The blocked domains whose reports are dropped, read once and held in the cache."""
    known = cache.get(REPORTS_REFUSED_KEY)
    if known is None:
        known = frozenset(
            FediDomainBlock.objects.filter(reject_reports=True).values_list("domain", flat=True)
        )
        cache.set(REPORTS_REFUSED_KEY, known, DOMAIN_BLOCKS_TTL)
    return known


def refuses_reports_from(host: str) -> bool:
    """Whether a host's reports are dropped, through its own block or its parent domain's."""
    host = host_name(host)
    refused = domains_refusing_reports()
    while host:
        if host in refused:
            return True
        host = host.partition(".")[2]
    return False


def forget_domain_blocks() -> None:
    cache.delete_many([DOMAIN_BLOCKS_KEY, SERVERS_KEPT_KEY, REPORTS_REFUSED_KEY])


def account_blocks() -> dict[str, str]:
    """Map every blocked account's address, bare, to how far it is kept, held in the cache.

    Forgotten on a change (:func:`forget_account_blocks`).
    """
    known = cache.get(ACCOUNT_BLOCKS_KEY)
    if known is None:
        known = dict(FediAccountBlock.objects.values_list("actor_id", "severity"))
        known.update(_members_kept_back())
        cache.set(ACCOUNT_BLOCKS_KEY, known, DOMAIN_BLOCKS_TTL)
    return known


# A member limited or suspended by moderators is kept as another server's account would be; one
# leaving at their own request as suspended; a frozen one still reads and is read.
_KEPT_AS = {
    Restriction.LIMITED: FediAccountBlock.Severity.LIMIT,
    **dict.fromkeys(HIDDEN_RESTRICTIONS, FediAccountBlock.Severity.SUSPEND),
}


def _members_kept_back() -> dict[str, str]:
    # A limit whose time has passed does not hold before the hourly sweep lifts it
    # (``restriction_in_force``); a suspension holds whatever the date.
    in_force = models.Q(user__userprofile__restriction__in=HIDDEN_RESTRICTIONS) | (
        models.Q(user__userprofile__restriction=Restriction.LIMITED)
        & (
            models.Q(user__userprofile__restriction_ends_at__isnull=True)
            | models.Q(user__userprofile__restriction_ends_at__gt=timezone.now())
        )
    )
    rows = FediActor.objects.filter(in_force).values_list(
        "actor_id", "user__userprofile__restriction"
    )
    return {actor_id.rstrip("/"): _KEPT_AS[restriction] for actor_id, restriction in rows}


def is_suspended_member(user) -> bool:
    """Whether ``user``, a member here, is hidden as suspended: by moderators, or leaving."""
    profile = getattr(user, "userprofile", None)
    return getattr(profile, "restriction", "") in HIDDEN_RESTRICTIONS


def forget_account_blocks() -> None:
    cache.delete(ACCOUNT_BLOCKS_KEY)


def account_block_of(address: str) -> str | None:
    """Return how far the account at ``address`` is kept by a block on it alone, or ``None``."""
    return account_blocks().get((address or "").rstrip("/"))


def blocked_accounts(severity: str) -> list[str]:
    """Every spelling of the addresses of the accounts kept that far, for a query's ``__in``."""
    return [
        spelling
        for address, kept in account_blocks().items()
        if kept == severity
        for spelling in (address, f"{address}/")
    ]


def nearest_block(host: str, blocks: Mapping[str, str]) -> str | None:
    """Return how far ``blocks`` keep a host, through its own block or its parent domain's."""
    host = host_name(host)
    while host:
        if host in blocks:
            return blocks[host]
        host = host.partition(".")[2]
    return None


def domain_block_of(host: str) -> str | None:
    """Return how far a host is kept, by the blocks as the cache has them."""
    return nearest_block(host, domain_blocks())


def kept_servers() -> dict[str, str]:
    """Map every server this one holds accounts of to how far it is kept, if it is.

    A server first seen under a blocked domain has it read again (:mod:`fedi.receivers`).
    """
    blocks = domain_blocks()
    if not blocks:
        return {}
    known = cache.get(SERVERS_KEPT_KEY)
    if known is None:
        held = set(FediRemoteActor.objects.order_by().values_list("server", flat=True).distinct())
        held |= set(FediReply.objects.order_by().values_list("author_server", flat=True).distinct())
        known = dict(blocks)
        known.update(
            (server, kept) for server in held if server and (kept := domain_block_of(server))
        )
        cache.set(SERVERS_KEPT_KEY, known, DOMAIN_BLOCKS_TTL)
    return known


def addressed_on(domains: list[str], field: str) -> models.Q:
    """Match the rows whose ``field``, an address, is on one of ``domains`` or below it.

    A regex on every row, for tables with no server column.
    """
    stop = f"[.{''.join(IDNA_STOPS)}]"
    matched = models.Q(pk__in=[])
    for domain in domains:
        for spelling in _spellings(domain):
            name = stop.join(re.escape(label) for label in spelling.split("."))
            pattern = rf"^https?://([^/@]*@)?([^/@]*{stop})?{name}{stop}?(:[0-9]+)?(/|$)"
            matched |= models.Q(**{f"{field}__iregex": pattern})
    return matched


def _spellings(domain: str) -> set[str]:
    try:
        return {domain, idna.decode(domain)}
    except idna.IDNAError:
        return {domain}


# The column naming the server of the account at each address; ``None`` for an account of this
# server, which only its own limit or suspension reaches.
SERVER_OF_ACCOUNT = {
    "remote_actor__id": "remote_actor__server",
    "booster__id": "booster__server",
    "activity__remote_actor__id": "activity__remote_actor__server",
    "author_actor_id": "author_server",
    "actor__actor_id": None,
    "user__fediactor__actor_id": None,
}


def suspended_servers() -> list[str]:
    """Name every server nothing is read from, from :func:`kept_servers`."""
    suspend = FediDomainBlock.Severity.SUSPEND
    return [name for name, kept in kept_servers().items() if kept == suspend]


def off_the_blocked_domains(actor: FediActor | None, field: str, *, widely: bool = False):
    """Match the rows whose ``field`` names an account a moderator's block keeps from a reader.

    Limited: anything by an account ``actor`` does not follow, or all of a feed (``widely``).
    """
    if field not in SERVER_OF_ACCOUNT:
        raise ValueError(f"No column names the server of {field!r}: add it to SERVER_OF_ACCOUNT.")
    server = SERVER_OF_ACCOUNT[field]
    suspend, limit = FediDomainBlock.Severity.SUSPEND, FediDomainBlock.Severity.LIMIT
    kept = kept_servers() if server else {}
    servers_gone = [name for name, severity in kept.items() if severity == suspend]
    servers_far = [name for name, severity in kept.items() if severity == limit]
    accounts_gone = blocked_accounts(suspend)
    accounts_far = blocked_accounts(limit)
    if not (servers_gone or servers_far or accounts_gone or accounts_far):
        return None
    matched = models.Q(**{f"{field}__in": accounts_gone})
    far = models.Q(**{f"{field}__in": accounts_far})
    if server:
        matched |= models.Q(**{f"{server}__in": servers_gone})
        far |= models.Q(**{f"{server}__in": servers_far})
    if servers_far or accounts_far:
        if actor is not None and not widely:
            followed = actor.following.filter(state=FediFollowing.ACCEPTED)
            far &= ~models.Q(**{f"{field}__in": followed.values("remote_actor_id")})
        if actor is not None:
            far &= ~models.Q(**{field: actor.actor_id})
        matched |= far
    return matched


# How long a report's words may run once kept; Mastodon holds another server's to the same.
REPORT_COMMENT_MAX = 5000
REPORT_POSTS_MAX = 20


class ReportOrigin(models.TextChoices):
    MEMBER = "member", pgettext_lazy("report origin", "A member here")
    SERVER = "server", pgettext_lazy("report origin", "Another server")
    NOTICE = "notice", pgettext_lazy("report origin", "The public form")


class ReportCategory(models.TextChoices):
    # Never sent on: a Flag carries none, and one received is "other".
    SPAM = "spam", pgettext_lazy("report category", "Spam")
    ILLEGAL = "illegal", pgettext_lazy("report category", "Illegal content")
    VIOLATION = "violation", pgettext_lazy("report category", "Breaks a rule of this server")
    OTHER = "other", pgettext_lazy("report category", "Something else")


class ReportOutcome(models.TextChoices):
    ACTION_TAKEN = "action_taken", pgettext_lazy("report outcome", "Action taken")
    NO_VIOLATION = "no_violation", pgettext_lazy("report outcome", "No violation")


class ForwardState(models.TextChoices):
    NOT_ASKED = "", pgettext_lazy("report forward", "Not sent on")
    PENDING = "pending", pgettext_lazy("report forward", "Being sent on")
    SENT = "sent", pgettext_lazy("report forward", "Sent on")
    FAILED = "failed", pgettext_lazy("report forward", "Could not be sent on")


class FediReport(models.Model):
    """An account reported to this server's moderators, with the posts it is about.

    Forwarded to the reported server by this server's actor, so the member is never named there.
    """

    origin = models.CharField(
        max_length=10, choices=ReportOrigin.choices, default=ReportOrigin.MEMBER
    )
    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reports_made",
    )
    sent_by = models.URLField(max_length=NOTE_ID_MAX, blank=True)
    account = models.URLField(max_length=NOTE_ID_MAX, blank=True)
    account_copy = models.JSONField(default=dict, blank=True)
    posts = models.JSONField(default=list, blank=True)
    category = models.CharField(
        max_length=10, choices=ReportCategory.choices, default=ReportCategory.OTHER
    )
    # The rules a report says were broken, as worded when cited: rules are reworded later.
    rules = models.JSONField(default=list, blank=True)
    comment = models.TextField(max_length=REPORT_COMMENT_MAX, blank=True)
    # Whether the words may go to the account's server: only when their author asked. Forwarding
    # sends the account and posts, never words written for the moderators.
    comment_shared = models.BooleanField(default=False)
    # The Flag's id, minted here for ours: the same Flag delivered twice is one report.
    ap_id = models.URLField(max_length=NOTE_ID_MAX, unique=True)
    forward = models.CharField(
        max_length=10, choices=ForwardState.choices, default=ForwardState.NOT_ASKED, blank=True
    )
    # When last sent on, so one whose delivery never reported back may be sent again after the
    # retries.
    forward_asked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reports_resolved",
    )
    outcome = models.CharField(max_length=20, choices=ReportOutcome.choices, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["resolved_at", "-created_at"]),
            models.Index(fields=["account", "resolved_at"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(outcome="") | models.Q(resolved_at__isnull=False),
                name="fedi_report_outcome_once_closed",
            ),
            models.CheckConstraint(
                condition=models.Q(category="violation") | models.Q(rules=[]),
                name="fedi_report_rules_only_for_a_violation",
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"Report<{self.account}>"

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None

    @property
    def account_shown(self) -> dict:
        """What the account showed of itself, every key there even when nothing was copied."""
        shown = {"name": "", "handle": "", "summary": "", "summary_is_html": False, "avatar": ""}
        return {**shown, "url": "", **(self.account_copy or {})}

    @property
    def sent_by_server(self) -> str:
        return urlsplit(self.sent_by).hostname or ""


class FediReportedPost(models.Model):
    """One post a report is about, copied as it read when the report was made.

    The post may since be withdrawn, edited or narrowed.
    """

    report = models.ForeignKey(FediReport, on_delete=models.CASCADE, related_name="snapshots")
    note_id = models.CharField(max_length=NOTE_ID_MAX)
    url = models.URLField(max_length=NOTE_ID_MAX, blank=True)
    published = models.DateTimeField(null=True, blank=True)
    summary = models.TextField(blank=True)
    content = models.TextField(blank=True)
    # By address only, nothing is downloaded: a picture the author's server removes is gone here
    # too.
    media = models.JSONField(default=list, blank=True)
    reach = models.CharField(max_length=10, blank=True)
    in_reply_to = models.CharField(max_length=NOTE_ID_MAX, blank=True)
    # Named by the report but not held when made, so nothing was copied: a Flag may name a post
    # never received.
    missing = models.BooleanField(default=False)
    taken_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["report", "note_id"], name="fedi_reported_post_once_per_report"
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"ReportedPost<{self.note_id}>"

    @property
    def reach_label(self) -> str:
        if self.reach == Visibility.DIRECT:
            return pgettext_lazy("who may read a post", "The accounts it names")
        return dict(Visibility.choices).get(self.reach, "")


def out_of_sight(actor: FediActor, field: str, *, muted_too: bool = True) -> models.Q:
    """Match the rows whose ``field`` names an account ``actor`` is not to be shown.

    Whoever they blocked or muted, and whoever blocked them; ``muted_too`` False: blocks only.
    """
    muted = (
        models.Q(**{f"{field}__in": actor.mutes.values("remote_actor_id")})
        if muted_too
        else models.Q(pk__in=[])
    )
    return (
        models.Q(**{f"{field}__in": actor.blocks.values("remote_actor_id")})
        | muted
        | models.Q(**{f"{field}__in": actor.blocked_by.values("remote_actor_id")})
        | models.Q(
            **{
                f"{field}__in": FediBlocking.objects.filter(remote_actor_id=actor.actor_id).values(
                    "actor__actor_id"
                )
            }
        )
    )


def apart_from_the_thread() -> models.Q:
    """Match the answers whose author was blocked by whoever they answer here.

    Whenever the block was made; the blocker's own answers stay, as on Mastodon.
    """
    return _blocked_by("parent__actor__actor_id") | _blocked_by("parent_reply__author_actor_id")


def _blocked_by(answered: str) -> models.Q:
    """Match the answers whose author the account of ours at ``answered`` has blocked."""
    return models.Q(
        models.Exists(
            FediBlocking.objects.filter(
                actor__actor_id=models.OuterRef(answered),
                remote_actor_id=models.OuterRef("author_actor_id"),
            )
        )
    )


class FediReaction(models.Model):
    """A ``Like`` or an ``Announce`` one of this server's accounts put on a post.

    The activity is kept because an ``Undo`` must name it (§7.12).
    """

    LIKE = "Like"
    ANNOUNCE = "Announce"
    KIND_CHOICES = [(LIKE, "Like"), (ANNOUNCE, "Announce")]

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="reactions")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    object_id = models.CharField(max_length=NOTE_ID_MAX, db_index=True)
    ap_id = models.URLField(unique=True)
    # The Announce this server published, so its Undo reaches the same followers; a Like needs none.
    activity = models.ForeignKey(
        FediActivity,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reactions",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            # Liking twice is liking once: two taps on a slow phone are two requests.
            models.UniqueConstraint(
                fields=["actor", "kind", "object_id"], name="uniq_own_reaction"
            ),
        ]
        indexes = [
            models.Index(fields=["object_id", "kind"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.kind}<{self.ap_id}> → {self.object_id}"


class FediHiddenHashtag(models.Model):
    """A hashtag whose page shows nothing here, as Mastodon's "not listed" one.

    Its posts stay readable elsewhere; keyed as :func:`fedi.hashtags.hashtag_key` spells it.
    """

    key = models.CharField(max_length=100, unique=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["key"]

    def __str__(self) -> str:
        return f"#{self.key}"


SPAM_MIN_MENTIONS = 3
SPAM_NEW_ACCOUNT_HOURS = 24
SPAM_KEPT_DAYS = 14


class FediSpamSettings(models.Model):
    """How the moderators want strangers' mentions screened: one row, or none for the defaults.

    Held when a mention names many members, carries a listed word, or links from a new account.
    """

    enabled = models.BooleanField(default=True)
    min_mentions = models.PositiveSmallIntegerField(default=SPAM_MIN_MENTIONS)
    new_account_hours = models.PositiveSmallIntegerField(default=SPAM_NEW_ACCOUNT_HOURS)
    keywords = models.TextField(blank=True)
    kept_days = models.PositiveSmallIntegerField(default=SPAM_KEPT_DAYS)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(pk=1), name="fedi_spam_settings_is_one"),
            models.CheckConstraint(
                condition=models.Q(min_mentions__gte=1), name="fedi_spam_mentions_at_least_one"
            ),
        ]

    def __str__(self) -> str:
        return "Mention filter"
