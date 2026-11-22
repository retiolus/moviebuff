"""What somebody else did that concerns one of this server's accounts.

Never federated. ``ap_id`` is the causing activity (a redelivery tells once); the actor is copied.
"""

from django.conf import settings
from django.db import models

from fedi.models import NOTE_ID_MAX
from notifications.devices import device_name

# How far apart two events of the same kind may be to read as one, measured from when the pile
# opened: a slow trickle must not keep one group alive for months.
GROUP_WINDOW_HOURS = 12


class Notification(models.Model):
    """One thing that happened to a member, filed under the pile it belongs to."""

    FOLLOW = "follow"
    REQUEST = "request"
    ACCEPT = "accept"
    LIKE = "like"
    BOOST = "boost"
    REPLY = "reply"
    MENTION = "mention"
    # Raised by the moderators' hand, not by another account: no actor behind them.
    DECISION = "decision"
    OUTCOME = "outcome"
    APPEAL = "appeal"
    EXPORT = "export"
    # Raised by the member's own media server, which sent what nothing here could place.
    UNPLACED = "unplaced"
    # Raised for the staff, each only to whoever may act on it.
    ALERT_REPORT = "alert_report"
    ALERT_SIGN_UP = "alert_sign_up"
    ALERT_APPEAL = "alert_appeal"
    ALERT_HELD = "alert_held"
    ALERT_JOINED = "alert_joined"
    ALERT_HEALTH = "alert_health"
    ALERT_RELEASE = "alert_release"
    KIND_CHOICES = [
        (FOLLOW, "Follow"),
        (REQUEST, "Follow request"),
        (ACCEPT, "Accept"),
        (LIKE, "Like"),
        (BOOST, "Boost"),
        (REPLY, "Reply"),
        (MENTION, "Mention"),
        (DECISION, "Moderation decision"),
        (OUTCOME, "Report outcome"),
        (APPEAL, "Appeal answered"),
        (EXPORT, "Export ready"),
        (UNPLACED, "Titles to sort"),
        (ALERT_REPORT, "New report"),
        (ALERT_SIGN_UP, "Sign-up waiting"),
        (ALERT_APPEAL, "New appeal"),
        (ALERT_HELD, "Mention held"),
        (ALERT_JOINED, "New member"),
        (ALERT_HEALTH, "Health problem"),
        (ALERT_RELEASE, "New version"),
    ]

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications"
    )
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    # The activity behind the row. Unique per member: one answer can concern two of them at once.
    ap_id = models.URLField()

    actor_id = models.URLField()
    actor_name = models.CharField(max_length=255, blank=True, default="")
    actor_handle = models.CharField(max_length=255, blank=True, default="")
    actor_avatar_url = models.URLField(blank=True, default="")
    # A path, not an address: a peer's profile is read here too.
    actor_url = models.CharField(max_length=255, blank=True, default="")

    # The post it was done to. Empty for a follow, which puts the last hours' follows in one pile.
    object_id = models.CharField(max_length=NOTE_ID_MAX, blank=True, default="")
    # Where the line leads and what it says, settled at write: drawing never opens a payload.
    subject_url = models.CharField(max_length=NOTE_ID_MAX, blank=True, default="")
    subject_text = models.CharField(max_length=200, blank=True, default="")

    # Which pile this joins, decided once on the way in: reads group by this column alone.
    group_key = models.CharField(max_length=NOTE_ID_MAX + 60)
    # When that pile was opened, denormalised so the window is tested with the write's own lookup.
    group_opened_at = models.DateTimeField()

    created_at = models.DateTimeField(auto_now_add=True)
    # Read on its own by a push; older than ``UserProfile.notifications_seen_at`` is read too.
    read_at = models.DateTimeField(null=True, blank=True)

    # An alert a staff member dealt with, and who: kept by name too, so it survives their account.
    # Set with no one behind it for a problem that went away on its own.
    handled_at = models.DateTimeField(null=True, blank=True)
    handled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    handled_by_label = models.CharField(max_length=150, blank=True, default="")

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["recipient", "-created_at"]),
            models.Index(fields=["recipient", "kind", "-created_at"]),
            models.Index(fields=["recipient", "group_key"]),
            models.Index(fields=["object_id"]),
        ]
        constraints = [
            # A retried delivery is a delivery, not a second event.
            models.UniqueConstraint(
                fields=["recipient", "ap_id"], name="one_notification_per_event"
            ),
            models.CheckConstraint(
                condition=~models.Q(group_key=""), name="notification_belongs_to_a_group"
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.kind} for {self.recipient_id} by {self.actor_id}"


class PushDevice(models.Model):
    """A browser a member has asked to be told on, even with MovieBuff closed.

    Deleted when a push service says the address is gone: nothing expires, writing finds it.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="push_devices"
    )
    # Long because some services mint addresses with a token in the path.
    endpoint = models.URLField(max_length=500, unique=True)
    # The browser's public key and authentication secret, base64url as handed over.
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    # The User-Agent, a stranger's string kept as sent, read only for :attr:`name`.
    described_as = models.CharField(max_length=255, blank=True, default="")
    last_sent_at = models.DateTimeField(null=True, blank=True)
    # Why the last attempt failed, so a quietly broken device does not look healthy.
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"PushDevice<{self.user_id}> {self.endpoint[:40]}"

    @property
    def name(self) -> str:
        return device_name(self.described_as)
