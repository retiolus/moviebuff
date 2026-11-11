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

    What signs a fetch made for no member in particular: a peer that answers
    only signed requests answers nothing else, and one that answers anybody
    learns from it only that this server asked. One row, written the first time
    it is wanted; it follows nobody and posts nothing.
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
    # The Follow that asked, as its sender spelled it: an Accept or a Reject
    # sent later, once the member has decided, has to name that exact activity.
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
            # An account follows another once. Two of their requests landing
            # together each read no row and each wrote one, and a fanout walks
            # the rows: every post after that goes to the one inbox twice, and
            # the profile counts one follower as two. Worse, the table poisons
            # itself — the next Follow from that peer reaches a
            # ``get_or_create`` whose ``get`` now matches two rows and raises,
            # so the request cannot be answered at all.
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

    # Why a request has not arrived, in a word the page can put into the
    # reader's own language. What used to be stored here was the text of
    # whichever exception the worker caught, and that went under the button as
    # it stood: English whoever was reading, and an address with an HTTP status
    # on the end of it for somebody who only wanted to follow an account.
    #
    # Three answers, because there are three different things to do about them.
    # A server that says it has nobody by that name has been asked and has
    # answered; a server that says nothing may be being restarted; a server that
    # answers something unusable is a third case again — and only the first is
    # settled for good.
    NO_SUCH_ACCOUNT = "no_such_account"
    SERVER_SILENT = "server_silent"
    SERVER_REFUSED = "server_refused"
    # Deliveries to that server are stopped here (fedi.services.servers).
    DELIVERY_STOPPED = "delivery_stopped"

    # A reason also has to carry whether anything further is going to happen
    # about it. The page promised "it will be retried" under every failure,
    # including the last one, where by definition nothing would be.
    GAVE_UP = "gave_up:"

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
        constraints = [
            # Following somebody is a yes or a no, not a count. Two clicks
            # landing together each read no row and each wrote one, and the
            # second sent the peer a Follow it had already answered — with an
            # id of its own, so the Undo that a later unfollow references names
            # only one of the two and the peer keeps the other.
            models.UniqueConstraint(
                fields=["actor", "remote_actor_id"], name="fedi_following_unique_per_target"
            ),
        ]

    def __str__(self):
        return f"{self.remote_actor_id} ({self.state})"


# The longest note IRI we will store. Nothing near it exists in practice; the
# cap is here because a column can be indexed and a JSON document cannot, and an
# index needs a bound. A peer that sent something longer would have it kept
# short rather than have its delivery fail.
NOTE_ID_MAX = 500


def note_id_of(payload) -> str:
    """Return the IRI of the note an activity is about.

    Read once, when the activity is stored, rather than by every page that has
    to tell two activities about the same note apart. An edit is a second
    activity carrying the first one's object (ActivityPub §6.3), so this is what
    says the two belong together — and being a column, it is something the
    database can group by.

    Spelled the one way every other table spells a note's address — host in
    lower case, no slash on the end — and not the way the peer minted it. A
    reply, a peer's Like and a reaction of ours are all filed under the normalized
    spelling, and this column is what each of them is joined to: NeoDB mints
    its ids with a slash on the end, and kept as minted, none of its posts could
    be liked, answered or have its thread walked, because the address asked for
    never matched the one stored. The payload keeps the spelling as minted, and
    is where anything that goes back on the wire reads it from.
    """
    from fedi.utils import normalize_ap_id

    obj = payload.get("object") if isinstance(payload, dict) else None
    if isinstance(obj, dict):
        found = obj.get("id")
    elif isinstance(obj, str):
        # A Delete names its target as a bare IRI.
        found = obj
    else:
        found = None
    return normalize_ap_id(found)[:NOTE_ID_MAX] if isinstance(found, str) else ""


def settle_topic(row, obj) -> None:
    """Fill ``answers`` and ``about_a_title`` on an activity about to be saved."""
    from fedi.answers import answered_id
    from fedi.services.topic import names_a_title, thread_about_a_title

    obj = obj if isinstance(obj, dict) else {}
    row.answers = answered_id(obj)[:NOTE_ID_MAX]
    # A peer's post filed under one of our titles is about it, whatever its
    # payload spells: an older note linked to the film and said nothing else.
    filed = bool(getattr(row, "movie_id", None) or getattr(row, "show_id", None))
    row.about_a_title = filed or names_a_title(obj) or thread_about_a_title(row.answers)


def carry_topic_down(row, adding: bool) -> None:
    """Tell the answers already held under a post just stored that it is about a title."""
    if adding and row.about_a_title and row.type in ("Create", "Update"):
        from fedi.services.topic import spread_to_answers

        spread_to_answers(row.object_id)


class FediActivity(models.Model):
    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="activities")
    ap_id = models.URLField(unique=True)
    type = models.CharField(max_length=50)
    payload = models.JSONField()
    # What ``payload["object"]["id"]`` says, kept where it can be indexed.
    object_id = models.CharField(max_length=NOTE_ID_MAX, blank=True, default="", db_index=True)
    # Which shelf the note puts its subject on, worked out on the way out the
    # way ``FediRemoteActivity`` works it out on the way in. A member's own page
    # can show the entries behind a shelf rather than the shelf, and picking them
    # out of the payloads would mean reading every note to draw twenty.
    action = models.CharField(max_length=20, blank=True, default="")
    visibility = models.CharField(max_length=20, default="public")
    # A record of something that happened long ago, written by an import, as
    # against an announcement of something happening now. Both are public and
    # both are served — on the member's page, in their outbox — but only an
    # announcement is delivered and only an announcement belongs in a timeline.
    # See :mod:`fedi.backfill`. Not a visibility: this is public, and hiding it
    # behind a fourth value of that column would take it out of the outbox too.
    backfilled = models.BooleanField(default=False)
    # What the note answers, and whether it is about a film or a series — see
    # ``FediRemoteActivity``, which carries the same pair for the same reason.
    answers = models.CharField(
        max_length=NOTE_ID_MAX, blank=True, default="", db_default="", db_index=True
    )
    about_a_title = models.BooleanField(default=False, db_default=False)
    # The hashtags the note declares, which is what ``/tags/<word>`` reads.
    # See ``fedi.services.notes.filed_under`` for the spelling.
    hashtags = models.CharField(max_length=HASHTAGS_MAX, blank=True, default="", db_default="")
    # Addressed narrower than the entry it carries only because its author was
    # limited when it was written. An edit after the limit is lifted keeps it at
    # its address, as an edit under the limit does; nothing records otherwise
    # which of the two, the limit or the member, chose the narrower audience.
    narrowed_by_limit = models.BooleanField(default=False, db_default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            # How a page of somebody's movies is read: their activities, newest
            # first.
            models.Index(fields=["actor", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.type} {self.ap_id}"

    def save(self, *args, **kwargs):
        from fedi.backfill import is_backfilling
        from fedi.cards import note_action

        self.object_id = note_id_of(self.payload)
        obj = self.payload.get("object") if isinstance(self.payload, dict) else None
        self.action = note_action(obj) if isinstance(obj, dict) else ""
        adding = self._state.adding
        # Settled once, here, rather than at each of the half-dozen places a
        # signal decides whether to publish: a note written during a backfill is
        # one whatever built it, and the next signal to be written gets the rule
        # without having to know about it.
        if adding and is_backfilling():
            self.backfilled = True
        settle_topic(self, obj)
        self.hashtags = filed_under(obj)
        fields = kwargs.get("update_fields")
        # An edit rewrites the payload in place and says which columns it
        # touched; what the note now carries is one of them.
        if fields is not None and "payload" in fields:
            kwargs["update_fields"] = [
                *fields,
                "object_id",
                "action",
                "answers",
                "about_a_title",
                "hashtags",
            ]
        super().save(*args, **kwargs)
        carry_topic_down(self, adding)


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
            # One row per pair, because the pair is the question the row
            # answers: did this activity reach this follower. Twins made that
            # question ambiguous and the answer wrong — an edit fans a note out
            # again, and where the result of the second send went onto the first
            # row, the row the fanout had just written stayed ``queued`` for
            # good. A delivery that left with a 202 was on the books as never
            # sent, and a re-drive would have sent it twice.
            models.UniqueConstraint(
                fields=["activity", "follower"], name="fedi_delivery_unique_per_follower"
            ),
        ]

    def __str__(self):
        return f"{self.status} delivery of activity {self.activity_id}"


class FediReach(models.Model):
    """An activity of ours that a remote server is known to hold.

    A delivery's ``status`` only says how the latest send went, and an edit
    resets it. Whether a send ever landed is what decides the verb of the next
    one: a server that never got the post drops the ``Update`` an edit sends,
    and Mastodon ignores a ``Create`` naming a post it already holds. Kept per
    server, as :func:`server_of` spells it, because Mastodon and Takahē keep one
    copy of a post whichever of their accounts it came for; and apart from the
    delivery, which goes with the follower. An account that unfollows and follows
    again, or another account of that server following later, gets the next edit
    as an ``Update``. Naming no account, it outlives the one it was sent for.
    """

    activity = models.ForeignKey(FediActivity, on_delete=models.CASCADE, related_name="reaches")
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

    A server that holds somebody's posts only learns they are gone from a
    ``Delete`` naming the **actor** — one activity, not one per post — and that
    is what every other Fediverse implementation sends when an account is
    erased. ActivityPub §6.4 leaves the shape to the vocabulary; Mastodon reads
    this one and purges everything the actor ever published.

    It cannot go out the way anything else does. What a delivery normally leans
    on — the activity row, the follower row, and above all the private key that
    signs the request — is destroyed by the very cascade that makes the farewell
    necessary, and a queue is not drained inside a request cycle. So a farewell
    carries its own: the exact bytes to post, and the headers that were signed
    while there was still a key to sign with. No foreign key anywhere on it,
    deliberately — this row has to outlive the account it is about, and a
    foreign key is exactly the thing that would take it down with it.

    The signature is the reason it does not wait for ever. A peer verifies the
    ``Date`` these headers were signed with, and rejects one too far in the past;
    nothing here can re-sign, because there is nothing left to sign with. A
    farewell that has not landed inside the window is a farewell nobody will
    accept, so it is given up on rather than retried into a wall.

    Nothing about that window is enforced by the row itself: what carries a
    farewell is one Celery retry chain, and a broker that loses the message
    leaves the row pending with nobody coming back for it — neither posted nor
    given up on, and past the window still there naming the member. So the chain
    is not the only thing that reads these rows. A sweep does too, on its own
    clock, and it is the reason a lost task is a delay rather than a farewell
    nobody ever says — see :func:`fedi.services.farewell.pick_up_the_stranded`.

    Said or given up on, the row then goes. It has to: it names the member —
    their actor address, in the body and again in the key the headers are signed
    with — and it exists because somebody asked to stop existing here. Keeping it
    as a record of which server was never told would be keeping exactly what was
    asked to be destroyed, so what survives is the log line and not the row.
    """

    # Whose farewell. Kept as the address it was, not as a relation: the row it
    # would point at is gone by the time anybody reads this.
    actor_id = models.URLField()
    inbox = models.URLField(max_length=500)
    # The JSON exactly as it was signed. Re-serializing it would change the
    # bytes, and the digest in the headers is of these ones.
    body = models.TextField()
    headers = models.JSONField(default=dict, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    # When something was last done about this row: posted to the inbox, or
    # handed to a worker by the sweep. It is what tells a farewell still riding
    # a retry chain from one whose task is never coming back — the first is
    # touched at least every ``MAX_BACKOFF_S``, the second never again.
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_http_status = models.IntegerField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            # One farewell per inbox per actor. Two servers sharing an inbox are
            # told once, and a deletion replayed does not double the post.
            models.UniqueConstraint(
                fields=["actor_id", "inbox"], name="fedi_farewell_unique_per_inbox"
            ),
        ]

    def __str__(self):
        return f"Farewell for {self.actor_id} to {self.inbox}"


class FediAddressedInbox(models.Model):
    """An inbox known to hold something of one of our accounts, outside its followers'.

    An answer to an account it named, a Like or a boost told to a post's author,
    a follow, a block: each leaves something of the member's on a server that may
    hold none of their followers. So does a Like, a boost or an answer one of
    their posts received, since the reacting account's server fetched the post.
    When the member is erased that server is owed the same farewell as the
    others, and a farewell can only be signed for an inbox known before the key
    goes — see :class:`FediFarewell`. So the address is remembered when it is
    learnt, at the send or the reaction, rather than looked up at the erasure,
    where it would cost a fetch per account at the moment the account is being
    destroyed. Kept until the member goes, and shown nowhere: which servers a
    member wrote to is theirs, and only their farewell reads it. A reacting
    account's own inbox stays after that account is deleted: what it names is
    where the farewell is owed, and its server may still hold the post.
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
    # Verified, then kept back for the moderators: a stranger's mention that looks
    # like spam (``fedi.services.spam``). Nothing of it is stored or told until
    # one of them releases it.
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
    # Why it was held, as codes (``mentions``, ``keyword``, ``new_account``), and
    # the verified sender's actor document then, which releasing it needs.
    held_reasons = models.JSONField(default=list, blank=True)
    held_actor = models.JSONField(default=dict, blank=True)
    # The note a held row is about and the verified sender, each spelled the one
    # way, so that what is held of a note is found without reading any body: a
    # body is whatever its sender wrote, and a wave of them is too many to read.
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
    # Remote HTML, never rendered raw. Sanitized on the way out.
    summary = models.TextField(blank=True)
    profile_url = models.URLField(blank=True)
    # Only a MovieBuff server publishes viewings we know how to read.
    is_moviebuff = models.BooleanField(default=False)
    # Whether the server keeps a catalogue of works and shelves them the way this
    # one does — NeoDB and its siblings, which say so in NodeInfo by
    # advertising the ``neodb`` protocol beside ActivityPub.
    is_catalogue = models.BooleanField(default=False)
    # Whether the account answers each follow itself (``manuallyApprovesFollowers``),
    # so that following it reads as asking rather than as done.
    approves_followers = models.BooleanField(default=False, db_default=False)
    # When the outbox was last read, as opposed to updated_at which moves on
    # every profile view.
    last_synced_at = models.DateTimeField(null=True, blank=True)
    # How far down the outbox the reading of this account's history has got, and
    # whether it ever reached the bottom. Without them every run would read the
    # newest pages again and an account with more posts than one run can hold
    # would never be known past them.
    outbox_cursor = models.URLField(max_length=500, blank=True, default="")
    outbox_complete = models.BooleanField(default=False)
    host = models.CharField(max_length=255, db_index=True)
    # The server the account is on, by its address and spelled the one way
    # (:func:`server_of`): what a block on a domain is looked up by. ``host``
    # stays as the handle reads, which is what a page's address carries.
    server = models.CharField(max_length=253, blank=True, default="", db_default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["username", "host"]
        # Asked by equality only: a plain index, without the pattern one a
        # db_index CharField gets on PostgreSQL.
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

        What decides whether an account gets a page here — its shelves, what it
        has seen, what it means to see — or a card pointing at its own server.
        A sibling qualifies, and so does any catalogue: both say what somebody
        did with a work in terms this one can file, which is the whole of what
        such a page is drawn from.
        """
        return self.is_moviebuff or self.is_catalogue


class FediRemoteKey(models.Model):
    """A key a peer signs with, kept so a signed request is checked without asking.

    A GET is answered inside the request, where nothing may be fetched from
    anywhere, so the key it was signed with has to be here already. Kept under
    the ``keyId`` a signature names, which is not always the actor's address
    with a fragment: a server may publish its key at an address of its own.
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

    Rows are keyed on the activity, not on the note it carries: an edit arrives
    with a fresh activity id and is stored beside the one it supersedes. Which
    of the two a page shows is decided by :func:`fedi.selectors.newest_per_note`,
    and ``object_id`` is what lets it be decided in SQL.
    """

    remote_actor = models.ForeignKey(
        FediRemoteActor, on_delete=models.CASCADE, related_name="activities"
    )
    ap_id = models.URLField(unique=True)
    type = models.CharField(max_length=50)
    payload = models.JSONField()
    object_id = models.CharField(max_length=NOTE_ID_MAX, blank=True, default="", db_index=True)
    # What the note records — a viewing, a watchlist entry, or neither — worked
    # out once, on arrival. A page of somebody's movies counts each kind and
    # shows one of them; reading the payload to find out would mean reading
    # every payload.
    action = models.CharField(max_length=20, blank=True, default="")
    # Which title the entry is about, filed once the subject exists — see
    # ``fedi.services.remote_sync``, which resolves it as the note arrives. A
    # shelf is a page of titles, and finding them by opening one payload per
    # entry would mean reading a whole account to draw a screenful of it.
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
    # Where the entry stands in time: the day it says the thing was seen, failing
    # that the day it was posted. Empty when it says neither, and then — and only
    # then — the day it reached us stands in. An entry posted today about a viewing
    # from 2023 belongs among the things of 2023.
    marked_at = models.DateTimeField(null=True, blank=True)
    rating = models.FloatField(null=True, blank=True)
    # The post this note answers, spelled as ``object_id`` is, so that a post
    # arriving after its answers can find them.
    answers = models.CharField(
        max_length=NOTE_ID_MAX, blank=True, default="", db_default="", db_index=True
    )
    # Whether the note names a film or a series, or answers — however far up —
    # a post that does. What the feed of every server is kept to; see
    # :mod:`fedi.services.topic`.
    about_a_title = models.BooleanField(default=False, db_default=False)
    # The hashtags the note declares; see ``FediActivity.hashtags``.
    hashtags = models.CharField(max_length=HASHTAGS_MAX, blank=True, default="", db_default="")
    # Whether its author put it on public timelines — see :mod:`fedi.audience`.
    # A post held here only because somebody follows its author, or one kept
    # off the timelines by its author, is read by that follower and nobody else.
    listed = models.BooleanField(default=False, db_default=False)
    # Who it was written for: everyone, its author's followers, or the accounts
    # it names — see :mod:`fedi.audience`. What decides who here may read it
    # outside a feed: on its author's page, and under its own address. A row
    # written by code that predates the column is taken for the narrowest.
    audience = models.CharField(
        max_length=10,
        choices=[(value, value) for value in AUDIENCES],
        default=DIRECT_AUDIENCE,
        db_default=DIRECT_AUDIENCE,
    )
    # Every address it names, space-framed — see ``FediReply.addressees``. What
    # lets a page find, in SQL, the direct posts written to its reader.
    addressees = models.TextField(blank=True, default="", db_default="")
    # When the note says it was written. ``created_at`` says when this server
    # stored the row, which is not the same thing and is not even in the same
    # order: an outbox is served newest first, so a walk that reads one stores
    # the newest post first and the oldest last. Ordering a page of somebody's
    # posts by arrival therefore turns their history upside down. Never later
    # than the row landed here — a note claiming to have been written tomorrow
    # is one this server has already disproved by holding it today.
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["remote_actor", "-created_at"]),
            # How a page of somebody's posts is read: theirs, newest written
            # first.
            models.Index(fields=["remote_actor", "-published_at"]),
        ]

    def __str__(self):
        return f"{self.type} {self.ap_id}"

    def save(self, *args, **kwargs):
        # Imported here and not at module scope: what reads a note imports what
        # stores one, so naming it up here would close the circle.
        from fedi.cards import note_action, note_moment, note_published, note_rating
        from fedi.shelves import title_named_by

        self.object_id = note_id_of(self.payload)
        obj = self.payload.get("object") if isinstance(self.payload, dict) else None
        obj = obj if isinstance(obj, dict) else {}
        self.action = note_action(obj) if obj else ""
        self.marked_at = note_moment(obj) if obj else None
        self.rating = note_rating(obj) if obj else None
        # ``created_at`` is not readable here on an insert — the column is filled
        # as the row goes out — so the ceiling is now, which is the same instant
        # to within the write.
        self.published_at = note_published(obj, timezone.now()) if obj else None
        # Whatever the payload names and this server already holds. A title it
        # names and we have never seen is filed by the ingestion that fetches it,
        # once it exists — see fedi.services.remote_sync.
        self.movie, self.show = title_named_by(obj) if obj else (None, None)
        adding = self._state.adding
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
        carry_topic_down(self, adding)


class FediBoost(models.Model):
    """A post a followed account passed on, written by somebody else.

    The post itself is stored the way any other is — under the account that
    wrote it, so a page of somebody's films holds what they watched and not
    what a reader of theirs happened to pass on. This row is the passing on:
    who did it, and which post, and nothing of the post itself.

    Keyed on the ``Announce``, because that is what an ``Undo`` names when the
    boost is taken back (ActivityPub §7.12), and because the same delivery
    twice has to leave one row.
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
            # How a feed reads them: everything the accounts on it passed on,
            # newest first.
            models.Index(fields=["booster", "-created_at"]),
        ]

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"Announce<{self.ap_id}> → {self.activity_id}"


class FediRemoteReview(models.Model):
    """A viewing a peer published, filed under the movie it is about.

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
    # The warning its author put over the note (``summary``), as plain text: the
    # words are folded behind it wherever they are drawn.
    warning = models.TextField(blank=True, default="", db_default="")
    # What the peer says it watched the movie on, when it says so at all.
    watched_date = models.DateField(null=True, blank=True)
    published = models.DateTimeField(null=True, blank=True)
    # The note on the instance that published it, so the origin stays reachable.
    url = models.URLField(blank=True)
    # Who the note it was read from was written for — see :mod:`fedi.audience`.
    # Only a public one is shown on a title's page or counted in its average.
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

    Keyed on that post, as NeoDB keys its copies: a Delete, a Like, an answer and a
    report all name the post and never the list. One row per list per account all
    the same: a list re-addressed is a new post carrying the same list, and the
    newer post stands for it (see :mod:`fedi.services.remote_lists`).
    """

    remote_actor = models.ForeignKey(
        FediRemoteActor, on_delete=models.CASCADE, related_name="lists"
    )
    # The post's address, spelled as ``FediRemoteActivity.object_id`` is.
    note_id = models.CharField(max_length=NOTE_ID_MAX, unique=True)
    # The list's own address, spelled the same way.
    list_id = models.CharField(max_length=NOTE_ID_MAX)
    # The list's own address as its server minted it: what a page links to. Never
    # the envelope's ``href``, which a peer could point anywhere.
    href = models.URLField(max_length=NOTE_ID_MAX)
    name = models.CharField(max_length=255, blank=True, default="")
    # Plain text, as typed; escaped wherever it is drawn.
    description = models.TextField(blank=True, default="")
    # The warning its author put over the post carrying it (``summary``), as
    # plain text: the name and description are their words, folded behind it.
    warning = models.TextField(blank=True, default="", db_default="")
    # Who the post carrying it was written for, as for ``FediRemoteActivity``.
    audience = models.CharField(
        max_length=10,
        choices=[(value, value) for value in AUDIENCES],
        default=DIRECT_AUDIENCE,
    )
    listed = models.BooleanField(default=False)
    addressees = models.TextField(blank=True, default="")
    published = models.DateTimeField()
    updated = models.DateTimeField()
    # ``totalItems`` as the peer declares it, which may be more than is read.
    total = models.PositiveIntegerField(default=0)
    items_url = models.URLField(max_length=NOTE_ID_MAX, blank=True, default="")
    # The ``updated`` of the envelope whose titles the items are; behind ``updated``
    # while a walk is owed.
    items_updated = models.DateTimeField(null=True, blank=True)
    items_tries = models.PositiveSmallIntegerField(default=0)
    # Whether the last read of its titles stopped at a cap, of pages, titles or
    # time: what tells a list cut short from one whose titles could not be read.
    items_capped = models.BooleanField(default=False, db_default=False)
    # When its titles next need a walk or a look-up; while a read holds it, when that
    # hold ends. Empty when nothing is owed. See fedi.services.remote_list_reading.
    read_after = models.DateTimeField(null=True, blank=True, db_index=True)
    # When the hold of the read queued or running ends, which ``read_after`` cannot
    # tell from a read merely set for later: what a site's share of readers counts.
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

    # A book, a record, a season: nothing a list here holds.
    OTHER = "other"
    # Its document could not be read, after every try.
    UNREADABLE = "unreadable"


class FediRemoteListItem(models.Model):
    """One work on a peer's list, in the peer's order, filed under ours once it is known.

    Shown when it names a work; pending while it names none and is not
    ``unmatched``. A title deleted here empties ``movie`` or ``show`` and so
    returns its item to pending, to be looked up again.
    """

    list = models.ForeignKey(FediRemoteList, on_delete=models.CASCADE, related_name="items")
    # Zero-based, in the peer's order.
    position = models.PositiveIntegerField()
    # ``withRegardTo`` as first sent.
    work_url = models.URLField(max_length=NOTE_ID_MAX)
    # ``commentText``: plain text, never markup.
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
    # A copy read as a member and refused to them: since when, how many times
    # (one a day at most), and when last — see fedi.remote_state.count_refusal.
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


# --- Replies -----------------------------------------------------------------


class FediReplyQuerySet(models.QuerySet):
    def answering_ours(self):
        """The answers to a post of this server's, or to an answer one of its accounts wrote."""
        return self.filter(
            models.Q(parent_reply__isnull=True, parent__isnull=False)
            | models.Q(parent_reply__author_actor_id__in=FediActor.objects.values("actor_id"))
        )

    def readable_by(self, actor=None, *, removed_too=False):
        """The answers ``actor`` may read — everyone's, when there is no actor.

        Public answers to anyone. Beyond those, an account reads what it wrote,
        what names it, and what was written for the followers of an account it
        follows — and none of what an account it is kept from wrote
        (:func:`out_of_sight`), nor what a server or an account kept away sent
        (:func:`off_the_blocked_domains`). Nobody reads, under a post, an answer
        from an account its author blocked (:func:`apart_from_the_thread`).
        ``actor`` is this server's :class:`FediActor` for the reader.

        Nor an answer a moderator removed (:class:`FediRemovedPost`), unless
        ``removed_too``: a thread keeps its place, drawn as removed, so the
        answers under it keep theirs (:func:`fedi.selectors.strip_replies`).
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
    # Read off the author's address, as :attr:`FediRemoteActor.server` is.
    author_server = models.CharField(max_length=253, blank=True, default="", db_default="")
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

    # Who it was written for, read off ``raw`` — see :mod:`fedi.audience` — and
    # every address it names, space-framed so one is found without matching a
    # longer one. What :meth:`FediReplyQuerySet.readable_by` decides on.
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
            models.Index(fields=["parent_note_id"]),
            models.Index(fields=["published"]),
            models.Index(fields=["author_server"]),
        ]

    def __str__(self):
        return f"Reply<{self.ap_id}> → {self.parent_note_id}"

    def save(self, *args, **kwargs):
        # Settled here, where every path that stores an answer passes: the
        # inbox, the outbox walk, and an answer written on this server.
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


class FediBlock(models.Model):
    """A peer who has blocked one of this server's accounts (ActivityPub §7.5).

    Only that direction. A ``Block`` arriving here is somebody else's server
    saying it will no longer carry anything between the two, so the follow goes
    both ways at once — and the row stays behind so a member cannot spend the
    next month with a follow request that will never be answered.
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

    The other direction from :class:`FediBlock`, and the same meaning: nothing is
    carried between the two again. A peer is told, so that its server keeps our
    member's posts from them too, which nothing here could do on its own.
    """

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="blocks")
    remote_actor_id = models.URLField()
    # The Undo that lifts it names this Block (ActivityPub §6.10). Empty for an
    # account of this server, to whom nothing is sent.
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
    """An account one of ours no longer hears from, without its knowing.

    Nothing about it leaves this server: unlike a block, nothing is cut, and the
    account may go on following ours. What it posts, boosts and answers is kept
    off our member's pages, and what it does to them raises no notification.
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
    """A whole server this one stops dealing with, keeps at a distance, or hears no report from.

    Its subdomains go with it. Suspended, nothing comes in from it or goes out to
    it, and the follows across are cut. Limited, it is kept off the feeds of
    strangers: a member reads it only where they follow one of its accounts,
    and a follow from it is a request for its member to answer. With neither,
    a block only carries what it refuses, its reports.
    """

    class Severity(models.TextChoices):
        SUSPEND = "suspend", _("Suspend")
        LIMIT = "limit", _("Limit")
        NOOP = "noop", pgettext_lazy("domain block severity", "Neither")

    domain = models.CharField(max_length=253, unique=True)
    severity = models.CharField(max_length=10, choices=Severity.choices)
    # For the moderators: nobody else is shown it.
    reason = models.TextField(blank=True)
    # What the About page says of it, for anybody to read.
    public_comment = models.TextField(blank=True)
    # The About page shows the name half hidden, so that naming a server one
    # keeps away is not also pointing everybody to it.
    obfuscate = models.BooleanField(default=False)
    # Its Flags are dropped on arrival.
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
        """The name as the About page writes it: whole, or its middle hidden.

        Mastodon's way, so that a reader comparing lists sees the same thing: a
        quarter of the letters kept at each end, the dots kept everywhere.
        """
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

    One row per server name spelled as :func:`server_of` spells it. Deliveries
    stop once it has failed on enough distinct days, and start again when it
    answers one, or when it sends something here that checks out.
    """

    host = models.CharField(max_length=253, unique=True)
    first_seen_at = models.DateTimeField(default=timezone.now)
    # When it last sent something here that checked out, to the hour.
    last_seen_at = models.DateTimeField(null=True, blank=True)
    # What its NodeInfo says it runs, as last read.
    software = models.CharField(max_length=64, blank=True)
    version = models.CharField(max_length=64, blank=True)
    software_read_at = models.DateTimeField(null=True, blank=True)
    # The days, ``YYYY-MM-DD``, on which a delivery to it failed since the last
    # one that went through.
    failure_days = models.JSONField(default=list, blank=True)
    delivery_paused_at = models.DateTimeField(null=True, blank=True)
    # Paused by a moderator rather than by its failures: only a moderator lifts it.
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

    What a domain block does, for one account. Suspended, nothing comes in from
    it or goes out to it, the follows across are cut without a word, and what it
    posted is out of sight until a moderator purges it. Limited, it is kept off
    the feeds of strangers, and a follow from it is a request for its member to
    answer. Keyed by the account's address rather than its row here, which a
    purge deletes and the next visit makes again.
    """

    class Severity(models.TextChoices):
        SUSPEND = "suspend", _("Suspend")
        LIMIT = "limit", _("Limit")

    # Without its trailing slash: :func:`fedi.utils.actor_spellings` finds both.
    actor_id = models.URLField(max_length=500, unique=True)
    # ``@name@host`` as it was known when blocked, for pages after a purge.
    handle = models.CharField(max_length=255, blank=True)
    severity = models.CharField(max_length=10, choices=Severity.choices)
    # For the moderators: nobody else is shown it.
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

    Kept beside the post rather than on its row, which a new delivery or a walk
    of its thread writes again: whatever arrives, it stays out of sight until a
    moderator restores it, or a purge of its author takes both. An answer leaves
    its place in the thread, said to be removed, so the answers under it keep
    theirs. Nothing is sent to its server.
    """

    # Spelled as ``FediRemoteActivity.object_id`` and ``FediReply.ap_id`` are.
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
# Forgetting the list on every change is what makes a block bite at once; this
# bounds how long a copy read just before a change, and written back after it,
# or a process the forgetting does not reach, can go on serving the old one.
DOMAIN_BLOCKS_TTL = 60


# What IDNA reads as a full stop besides the ASCII one: ideographic, full-width
# and half-width ideographic (UTS #46).
IDNA_STOPS = ("\u3002", "\uff0e", "\uff61")


def host_name(host: str) -> str:
    """Spell a server's name the one way the block list does.

    Lower case, no dot on the end, and in ASCII by IDNA 2008 (UTS #46): a server
    may write its own address in Unicode, which reaches the same machine as the
    punycode a moderator's block is kept under. Label by label, so that one IDNA
    refuses, such as one with an underscore, stays as written without keeping
    the domain above it in Unicode, where no block would know it.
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
        # A bracketed host that is not an IPv6 address: no server to name.
        return ""
    return host_name(host or "")


def domains_kept_away() -> dict[str, str]:
    """Map every domain a block keeps away to how far, as the table says now."""
    return dict(
        FediDomainBlock.objects.exclude(severity=FediDomainBlock.Severity.NOOP).values_list(
            "domain", "severity"
        )
    )


def domain_blocks() -> dict[str, str]:
    """Map every blocked domain to how far it is kept, read once and held in the cache.

    Asked on every feed, every delivery and every fetch, so it is not a query
    each time; whatever changes a block forgets it (:func:`forget_domain_blocks`).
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

    Asked wherever :func:`domain_blocks` is; whatever changes a block forgets it
    (:func:`forget_account_blocks`).
    """
    known = cache.get(ACCOUNT_BLOCKS_KEY)
    if known is None:
        known = dict(FediAccountBlock.objects.values_list("actor_id", "severity"))
        known.update(_members_kept_back())
        cache.set(ACCOUNT_BLOCKS_KEY, known, DOMAIN_BLOCKS_TTL)
    return known


# A member of this server limited or suspended by its moderators is kept as an
# account of another server would be (``users.models.Restriction``), and one
# leaving at their own request as a suspended one; a frozen one still reads and
# is read.
_KEPT_AS = {
    Restriction.LIMITED: FediAccountBlock.Severity.LIMIT,
    **dict.fromkeys(HIDDEN_RESTRICTIONS, FediAccountBlock.Severity.SUSPEND),
}


def _members_kept_back() -> dict[str, str]:
    # A limit whose time has passed no longer holds, though the hourly sweep has
    # not lifted it yet (``users.selectors_restrictions.restriction_in_force``);
    # the cache keeps it at most one more span. A suspension holds whatever the date.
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
    """Whether ``user``, a member of this server, is hidden as a suspended member is.

    Suspended by its moderators, or leaving at their own request.
    """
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

    The blocked domains themselves, and each server under one of them that an
    account here is on. A page then asks for a server name in a short list, which
    the index on it answers, rather than matching every row against every block.
    A server seen for the first time under a blocked domain has the list read
    again (see :mod:`fedi.receivers`). Built on :func:`domain_blocks` and kept as
    long, so a change reaches it within two of those spans at worst.
    """
    blocks = domain_blocks()
    if not blocks:
        return {}
    known = cache.get(SERVERS_KEPT_KEY)
    if known is None:
        # Unordered, or the models' own ordering would make every row distinct.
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

    However the address spells the server: in punycode or in Unicode, with a
    dot on the end, after a user name — and whichever of the stops IDNA reads as
    a dot separates its labels. A regular expression on every row, for the
    tables no name of a server is kept on; :func:`off_the_blocked_domains` is
    what a page asks.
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


# The column that names the server of the account at each address a page is
# narrowed by. ``None`` for an account of this server, which no domain block
# reaches: only its own limit or suspension does.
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

    Anything on a suspended domain, or by a suspended account; on a limited
    domain, or by a limited account, anything by an account ``actor`` does not
    follow, or everything when the page is a feed of strangers (``widely``).
    A member of this server is kept the same way by their own limit or
    suspension, never by a domain's. ``None`` when nothing is blocked, so a page
    pays nothing for lists that are empty. ``field`` is one of
    :data:`SERVER_OF_ACCOUNT`, which says where the server's name is kept.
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
            # A limited member of ours still reads what they wrote themselves.
            far &= ~models.Q(**{field: actor.actor_id})
        matched |= far
    return matched


# How long the words of a report may run once kept: what another server or a
# notice from somebody without an account says about it, which Mastodon holds
# to the same. A member's own report is held to a paragraph by its form.
REPORT_COMMENT_MAX = 5000
# How many posts one report may carry: as many as the form offers to tick.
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

    Made by one of our members, sent as a ``Flag`` by another server about one
    of ours, or sent through the public form by somebody who may have no
    account anywhere. A member's report may also go to the reported account's
    own server, sent by this server's actor so that the member is never named
    there. What the posts said when it was made is kept beside it
    (:class:`FediReportedPost`), since the posts themselves may go.
    """

    origin = models.CharField(
        max_length=10, choices=ReportOrigin.choices, default=ReportOrigin.MEMBER
    )
    # Ours, or empty for a report another server sent.
    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reports_made",
    )
    # The account that sent the Flag, for a report from another server.
    sent_by = models.URLField(max_length=NOTE_ID_MAX, blank=True)
    # Empty once the report is old enough to be kept without whom it was about.
    account = models.URLField(max_length=NOTE_ID_MAX, blank=True)
    # What the account showed of itself when it was reported: its name, its
    # handle, the words under its name and its picture.
    account_copy = models.JSONField(default=dict, blank=True)
    posts = models.JSONField(default=list, blank=True)
    category = models.CharField(
        max_length=10, choices=ReportCategory.choices, default=ReportCategory.OTHER
    )
    # The server's rules a report says were broken, each as it read when cited:
    # ``{"id", "text"}``. Rules are reworded, and what a decision cites is the
    # wording that stood when the report was made.
    rules = models.JSONField(default=list, blank=True)
    comment = models.TextField(max_length=REPORT_COMMENT_MAX, blank=True)
    # Whether the words may go with the report to the account's server: only
    # when whoever wrote them asked for it to go there. A moderator sending a
    # report on later sends the account and the posts, never words written for
    # this server's moderators alone.
    comment_shared = models.BooleanField(default=False)
    # The Flag's id: minted here for ours, as received for another server's, so
    # the same Flag delivered twice is one report.
    ap_id = models.URLField(max_length=NOTE_ID_MAX, unique=True)
    forward = models.CharField(
        max_length=10, choices=ForwardState.choices, default=ForwardState.NOT_ASKED, blank=True
    )
    # When it was last sent on, so that one whose delivery never reported back
    # may be sent again once every retry would have run.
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
    # Empty for a report closed before closing asked how it ended.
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

    The post may be withdrawn, edited, pruned or kept to its author's followers
    since; the moderators decide on what was reported. Kept while the report is
    open and for a while after it closes, then deleted.
    """

    report = models.ForeignKey(FediReport, on_delete=models.CASCADE, related_name="snapshots")
    # As its server minted it, which is the spelling it is looked up by there.
    note_id = models.CharField(max_length=NOTE_ID_MAX)
    url = models.URLField(max_length=NOTE_ID_MAX, blank=True)
    published = models.DateTimeField(null=True, blank=True)
    # The warning the author put over it, if any.
    summary = models.TextField(blank=True)
    # Sanitised the way a post is before it is drawn.
    content = models.TextField(blank=True)
    # What it carried, by address only: ``{"url", "type", "name"}``. Nothing is
    # downloaded, so a picture the author's server takes down is gone here too.
    media = models.JSONField(default=list, blank=True)
    # Public, unlisted, followers or direct, in the words a card uses.
    reach = models.CharField(max_length=10, blank=True)
    in_reply_to = models.CharField(max_length=NOTE_ID_MAX, blank=True)
    # Named by the report but not held here when it was made, so nothing was
    # copied: a Flag may name a post this server never received.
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
            # A peer's direct post is for the accounts it names, not for its author alone.
            return pgettext_lazy("who may read a post", "The accounts it names")
        return dict(Visibility.choices).get(self.reach, "")


def out_of_sight(actor: FediActor, field: str, *, muted_too: bool = True) -> models.Q:
    """Match the rows whose ``field`` names an account ``actor`` is not to be shown.

    Whoever they blocked or muted, and whoever blocked them, here or elsewhere:
    a block keeps both sides apart, and the reader is not shown the account that
    no longer wants to be read by them. Without ``muted_too``, only the blocks:
    what a block takes away, a mute leaves. Subqueries, so narrowing a page by
    this costs it no query of its own.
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

    The author of the post under it, and of the answer answered when that is one
    of ours. Whenever the block was made: what an account blocked wrote under
    its blocker's words, before or after, is read by nobody there. What the
    blocker wrote under theirs stays, as it does on Mastodon.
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

    The other way round from :class:`FediLike` and :class:`FediShare`, which
    hold what peers put on ours. Both kinds count towards the same numbers on a
    card, and one table for both reactions is what lets a page ask for them at once.

    The post is named by its IRI rather than by a foreign key: it may be ours or
    a peer's, and the two are kept in different tables. Taking a reaction back
    deletes the row, so a post carries only the reactions that still stand — and the
    activity that put it there is remembered until then, because an ``Undo``
    has to name it (ActivityPub §7.12).
    """

    LIKE = "Like"
    ANNOUNCE = "Announce"
    KIND_CHOICES = [(LIKE, "Like"), (ANNOUNCE, "Announce")]

    actor = models.ForeignKey(FediActor, on_delete=models.CASCADE, related_name="reactions")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    object_id = models.CharField(max_length=NOTE_ID_MAX, db_index=True)
    ap_id = models.URLField(unique=True)
    # The Announce this server published, so an Undo of it reaches the same
    # followers the boost did. A Like is addressed to one inbox and needs none.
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
            # Liking something twice is liking it once. Enforced here rather
            # than in the view, because two taps on a slow phone are two
            # requests and the second one is already on its way.
            models.UniqueConstraint(
                fields=["actor", "kind", "object_id"], name="uniq_own_reaction"
            ),
        ]
        indexes = [
            # How a page of posts counts them: every reaction on this screenful.
            models.Index(fields=["object_id", "kind"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"{self.kind}<{self.ap_id}> → {self.object_id}"


class FediHiddenHashtag(models.Model):
    """A hashtag whose page shows nothing here, as Mastodon's "not listed" one.

    The posts that carry it stay where else they are read; only the hashtag's own
    page goes quiet, saying the hashtag is not listed. Search still leads to that
    page. Keyed as :func:`fedi.hashtags.hashtag_key` spells it.
    """

    key = models.CharField(max_length=100, unique=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["key"]

    def __str__(self) -> str:
        return f"#{self.key}"


# What the moderators set the mention filter to, unless they changed it.
SPAM_MIN_MENTIONS = 3
SPAM_NEW_ACCOUNT_HOURS = 24
SPAM_KEPT_DAYS = 14


class FediSpamSettings(models.Model):
    """How the moderators want strangers' mentions screened: one row, or none for the defaults.

    A post that mentions members here, from an account none of them follows, is
    held when it names many of them, carries a listed word, or comes from an
    account this server never saw before the last day and carries a link.
    """

    enabled = models.BooleanField(default=True)
    min_mentions = models.PositiveSmallIntegerField(default=SPAM_MIN_MENTIONS)
    new_account_hours = models.PositiveSmallIntegerField(default=SPAM_NEW_ACCOUNT_HOURS)
    # One word or phrase a line, matched without regard to case.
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
