from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models
from django.utils import timezone

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization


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

    def save(self, *args, **kwargs):
        if not self.public_key_pem or not self.private_key_pem:
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            self.private_key_pem = key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            ).decode()
            self.public_key_pem = key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            ).decode()
        super().save(*args, **kwargs)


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
    inbox = models.URLField()
    shared_inbox = models.URLField(blank=True)
    display_name = models.CharField(max_length=255, blank=True)
    avatar_url = models.URLField(blank=True)
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=PENDING)
    last_http_status = models.IntegerField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class FediFollowing(models.Model):
    PENDING = "pending"
    ACCEPTED = "accepted"
    STATE_CHOICES = [
        (PENDING, "Pending"),
        (ACCEPTED, "Accepted"),
    ]

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="following")
    remote_actor_id = models.URLField()
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=PENDING)
    # ActivityPub §6.10 requires an Undo to reference the original Follow ID.
    follow_ap_id = models.URLField(blank=True)
    # Why the Follow never reached its target, so a stuck request can say so.
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]


class FediActivity(models.Model):
    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="activities")
    ap_id = models.URLField(unique=True)
    type = models.CharField(max_length=50)
    payload = models.JSONField()
    visibility = models.CharField(max_length=20, default="public")
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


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


class FediInboxActivity(models.Model):
    """Inbound ActivityPub message awaiting processing."""

    RECEIVED = "received"
    PROCESSED = "processed"
    FAILED = "failed"
    STATUS_CHOICES = [
        (RECEIVED, "Received"),
        (PROCESSED, "Processed"),
        (FAILED, "Failed"),
    ]

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="inbox_activities")
    body = models.TextField()
    headers = models.JSONField(default=dict, blank=True)
    method = models.CharField(max_length=10, default="POST")
    path = models.CharField(max_length=500, default="")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=RECEIVED)
    retry_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class FediRemoteActor(models.Model):
    """Remote ActivityPub actor."""

    id = models.URLField(primary_key=True)
    username = models.CharField(max_length=255)
    display_name = models.CharField(max_length=255, blank=True)
    avatar_url = models.URLField(blank=True)
    # Remote HTML, never rendered raw. Sanitized on the way out.
    summary = models.TextField(blank=True)
    profile_url = models.URLField(blank=True)
    # Only a MovieBuff server publishes viewings we know how to read.
    is_moviebuff = models.BooleanField(default=False)
    # When the outbox was last read, as opposed to updated_at which moves on
    # every profile view.
    last_synced_at = models.DateTimeField(null=True, blank=True)
    host = models.CharField(max_length=255, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["username", "host"]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"@{self.username}@{self.host}"


class FediRemoteActivity(models.Model):
    """Activity received from a followed remote actor."""

    remote_actor = models.ForeignKey(
        FediRemoteActor, on_delete=models.CASCADE, related_name="activities"
    )
    ap_id = models.URLField(unique=True)
    type = models.CharField(max_length=50)
    payload = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)


class FediRemoteReview(models.Model):
    """A viewing a peer published, filed under the film it is about.

    Keyed on the Note's object id and not on the activity that carried it: an
    edit arrives as an ``Update`` with a fresh activity id but the same object,
    so the row is replaced rather than duplicated (ActivityPub §6.3).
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
    # What the peer says it watched the film on, when it says so at all.
    watched_date = models.DateField(null=True, blank=True)
    published = models.DateTimeField(null=True, blank=True)
    # The note on the instance that published it, so the origin stays reachable.
    url = models.URLField(blank=True)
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


# --- Replies -----------------------------------------------------------------


class FediReply(models.Model):
    """
    Réponse (remote) à une Note locale.

    parent_note_id: l'ID ActivityPub de la Note locale (ex: https://example.com/notes/<uuid>)
    parent: lien pratique vers l'activité locale (Create/Update) portant la Note.
    ap_id: l'ID ActivityPub de la réponse (Note) distante.
    raw: payload JSON complet de l'objet Note distant.
    """

    parent = models.ForeignKey(
        "fedi.FediActivity",
        on_delete=models.CASCADE,
        related_name="replies",
        null=True,
        blank=True,
    )
    parent_note_id = models.URLField(db_index=True)
    ap_id = models.URLField(unique=True)

    # --- Threading ---
    parent_reply = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        related_name="children",
        null=True,
        blank=True,
        db_index=True,
    )
    parent_reply_ap_id = models.URLField(blank=True)  # l'ID ActivityPub du parent si distant
    depth = models.PositiveSmallIntegerField(default=1)  # 1 = top-level (répond à la note locale)

    author_actor_id = models.URLField()
    author_display_name = models.CharField(max_length=255, blank=True)
    author_username = models.CharField(max_length=255, blank=True)
    author_avatar_url = models.URLField(blank=True)
    author_profile_url = models.URLField(blank=True)

    content_html = models.TextField(blank=True)
    in_reply_to = models.URLField(blank=True)
    # ``conversation`` peut être un tag URN ou toute autre chaîne;
    # utiliser ``CharField`` évite la validation stricte d'URL qui
    # empêchait l'édition dans l'admin lorsque la valeur n'était pas
    # une URL complète.
    conversation = models.CharField(max_length=200, blank=True)

    published = models.DateTimeField()

    # Fields to handle edits (ActivityStreams 'updated')
    updated_remote = models.DateTimeField(null=True, blank=True)
    edit_count = models.PositiveIntegerField(default=0)
    raw_last_update = models.JSONField(default=dict, blank=True)

    deleted_at = models.DateTimeField(null=True, blank=True)

    raw = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["parent_note_id"]),
            models.Index(fields=["published"]),
        ]

    def __str__(self):
        return f"Reply<{self.ap_id}> → {self.parent_note_id}"


# --- Likes & Shares ---------------------------------------------------------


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


