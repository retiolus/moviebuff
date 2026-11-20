"""What somebody else did that concerns one of this server's accounts.

One row per event and one *group* per pile of them: thirty people liking the
same post is one line on the page, because a page that gave each of them a line
of its own would be unreadable for exactly the accounts that need it most.

None of this is federated. A notification is this server telling one of its own
members something, so it has no address on the wire and no peer ever fetches
one. The ``ap_id`` column holds the activity that *caused* it — which is what
makes the same delivery arriving twice tell the member once.

A row carries who did it, spelled out rather than pointed at. Half of these
accounts live on other servers and some will be gone by the time the row is
read, so the name, handle and picture are copied in the way
:class:`fedi.models.FediReply` copies them, and for the same reason.
"""

from django.conf import settings
from django.db import models

from fedi.models import NOTE_ID_MAX
from notifications.devices import device_name

# How far apart two events of the same kind, about the same thing, may be and
# still read as one. Measured from the moment the pile was opened, never from
# the last thing thrown on it, or a slow trickle of likes would keep one group
# alive for months and "and 47 others" would stop meaning anything.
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
    # The activity behind the row. Unique per member rather than outright: one
    # answer can concern two of them at once — whoever it replies to, and
    # whoever's post the thread hangs under — and each has to be told once.
    ap_id = models.URLField()

    actor_id = models.URLField()
    actor_name = models.CharField(max_length=255, blank=True, default="")
    actor_handle = models.CharField(max_length=255, blank=True, default="")
    actor_avatar_url = models.URLField(blank=True, default="")
    # Their page on this server. A path and not an address: a peer's profile is
    # read here too, and both routes are reversed rather than typed.
    actor_url = models.CharField(max_length=255, blank=True, default="")

    # The post it was done to. Empty for a follow, which is about a person and
    # not about anything written — and that emptiness is what puts every follow
    # of the last few hours in one pile.
    object_id = models.CharField(max_length=NOTE_ID_MAX, blank=True, default="")
    # Where the line leads when it is followed, and the one thing it says about
    # what happened: a title, or the words of an answer. Both are settled as
    # the row is written, so drawing a screenful never opens a payload.
    subject_url = models.CharField(max_length=NOTE_ID_MAX, blank=True, default="")
    subject_text = models.CharField(max_length=200, blank=True, default="")

    # Which pile this joins. Everything read back is grouped by this column
    # alone, so what belongs together is decided once, on the way in, where the
    # window can be applied — and never again by a page that has to be fast.
    group_key = models.CharField(max_length=NOTE_ID_MAX + 60)
    # When that pile was opened. Denormalised from the pile's oldest row so the
    # window can be tested with the one lookup the write already makes.
    group_opened_at = models.DateTimeField()

    created_at = models.DateTimeField(auto_now_add=True)
    # Read on its own, by opening it from a push, before the list was opened.
    # Everything older than ``UserProfile.notifications_seen_at`` is read too.
    read_at = models.DateTimeField(null=True, blank=True)

    # An alert somebody on the staff has dealt with, and who: every holder of
    # the capability was told, and each of them is to know it is done. Kept by
    # name too, so the line still says who once that account is gone. Set with
    # no one behind it for a problem that went away on its own.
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
            # How the page is read: this member's, newest first.
            models.Index(fields=["recipient", "-created_at"]),
            # The same, narrowed to one kind by the filter strip.
            models.Index(fields=["recipient", "kind", "-created_at"]),
            # Reading a pile back once the page knows which piles it is drawing.
            models.Index(fields=["recipient", "group_key"]),
            # Forgetting everything that pointed at a post that no longer exists.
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

    One row per browser and not per member: somebody reads this on a phone and
    on a desk, and each of the two hands the server its own address. The address
    is what the row is keyed on, because it is what the browser guarantees is
    unique and what it hands back unchanged every time.

    The two keys are the browser's, not ours. They are half of the encryption
    every push body goes through (RFC 8291) — the push service in the middle
    carries a blob it cannot read, and neither could this server once the
    message is sealed.

    A row is deleted the moment a push service says the address is gone. There
    is no sweep and nothing expires: a dead device is discovered by writing to
    it, which is the only way anybody finds out.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="push_devices"
    )
    # Where the push service takes messages for this browser. Long because some
    # services mint addresses with a token in the path.
    endpoint = models.URLField(max_length=500, unique=True)
    # The browser's public key and its authentication secret, base64url as the
    # subscription hands them over.
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    # Enough of what asked to tell two devices apart in a list: the User-Agent,
    # somebody else's string, kept as sent and read only for the names of a
    # browser and a system (see :attr:`name`).
    described_as = models.CharField(max_length=255, blank=True, default="")
    last_sent_at = models.DateTimeField(null=True, blank=True)
    # Why the last attempt failed, so a device that has quietly stopped working
    # says so instead of looking healthy.
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            # How a send reads them: every device this member is on.
            models.Index(fields=["user", "-created_at"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"PushDevice<{self.user_id}> {self.endpoint[:40]}"

    @property
    def name(self) -> str:
        """What the member's list calls this device: "Safari on iPhone"."""
        return device_name(self.described_as)
