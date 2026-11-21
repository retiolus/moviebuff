"""A media server a member has connected, and the raw events it sends here.

The server is theirs. This one never reads a library the maintainer happens to
run: a connection is made by the member who watches on it, for their own
account, and it carries their viewings and nobody else's. That premise is why
there is one connection per member per service rather than one per server, and
why nothing here is shared between accounts.

What a connection holds is a secret, a handful of preferences, and — for a few
seconds at a time — one credential. The live half needs none of the last: it is
push, their server calls a URL that carries the secret, and this one never calls
back. The other half, the one-shot backfill, does call out, and it has to do so
from a worker rather than from the request a member pressed the button in.

That is the whole of what the ``pull_`` columns are for. The task is handed a
primary key and nothing else; the address and the key wait here for the seconds
between the button and a worker picking the job up, and the key is wiped before
a single byte leaves this server. The alternative is passing it as a task
argument, where it would be written to the broker, to whatever the broker
persists to, and to whatever backs that up — none of which a member can reach or
delete. A row they own, cleared in seconds, is the smaller of the two evils, and
it is the one taken deliberately. Nothing here is a place to keep a credential,
and a future reader tidying these columns into a task argument would be undoing
the reason they exist.
"""

from __future__ import annotations

import secrets
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from moviebuff.viewings import Held

# Which kinds of server there are, and what each of them may be asked, is
# described next door in :mod:`connections.known_services` — one table the panel
# and the model both read, rather than a list here and a page that has to agree
# with it. Re-exported through this module because a connection's service is a
# thing about the row, and this is where a reader looks for it.
from .known_services import JELLYFIN, SERVICE_CHOICES  # noqa: F401

# How long a fetch is believed to still be going. The work itself is bounded far
# below this — one library is a minute at the outside — so what the rest of it
# covers is the wait in front of the worker. Past that, a stamp that is still
# standing means the run that set it never reported back, which happens for real:
# a worker killed outright never reaches the ``finally`` that clears it. The
# member is the one who pays for guessing this wrong in either direction. Too
# short and a panel offers a button beside a fetch that is genuinely running; too
# long and somebody whose worker died is told to wait for something that is never
# coming, with the form hidden and nothing on the page to press.
PULL_DEADLINE = timedelta(minutes=15)

# How long a Quick Connect code is worth showing. Not ours to choose: Jellyfin
# forgets a request ten minutes after it was opened, so a panel still displaying
# the code at eleven is displaying something their server has already thrown
# away. Matched deliberately rather than guessed under, because the member is
# walking to another machine and typing six characters, and every minute taken
# off this is a minute taken off them.
CODE_DEADLINE = timedelta(minutes=10)

# How long a member has to carry a binding code from this page to their media
# server. Longer than the Quick Connect deadline above, and for a different
# journey: that one is approved from a session already open, this one is typed
# into a settings page on another machine that may have to be woken up and signed
# in to first. Fifteen minutes is unhurried without leaving anything standing.
BIND_DEADLINE = timedelta(minutes=15)

# What a binding code is spelled with. Nothing in it can be misread aloud or
# retyped wrong: no zero beside an O, no one beside an I or an l. That costs five
# characters out of thirty-six and buys back every support conversation about a
# code that "does not work".
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"

# Eight of those is about eight hundred billion codes, against a window of
# fifteen minutes and a budget on how often the address that spends them may be
# called. Six would have been the familiar length and is what a media server uses
# for its own — but its own is only ever offered to a machine on the same
# network, and this one is offered to the open internet.
CODE_LENGTH = 8


def new_bind_code() -> str:
    """Return a fresh code for a member to carry to their media server."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def new_secret() -> str:
    """Return a fresh webhook secret.

    Nobody types this by hand, so it is made long enough that guessing it is not
    a strategy. The URL carrying it is the only proof an inbound request has
    that it comes from the server a member connected, which makes its length the
    whole of that authentication.
    """
    return secrets.token_urlsafe(32)


class MediaServerConnection(models.Model):
    """One member's own media server, and what they let it write here.

    ``remote_user_id`` is a pairing, not a filter for show. It is empty while the
    connection is new, because nothing on this side yet knows which account on
    their server the member watches under; the first event to arrive stamps it,
    and from then on every event naming a different remote user is refused
    instead of written. A household shares one media server, and the admin of
    one is free to forget the plugin's own per-user filter — when that happens,
    this is what stops a flatmate's evening landing on this member's account.
    Clearing it is therefore how a member re-pairs, and never something to do
    quietly on their behalf.

    ``record_favourites`` is the odd switch: today it can only apply to a
    backfill. That used to be a limit of the plugin on the other side, which
    threw away every reason a media server saves user data for except a played
    toggle and a rating change. MovieBuff's own plugin sends them, so the limit
    is now on this side alone — writing an intention onto a shelf from a star is
    the piece not yet built, and until it is, a starred film reaches the inbox
    and is passed over with a sentence saying so.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="server_connections"
    )
    service = models.CharField(max_length=20, choices=SERVICE_CHOICES, default=JELLYFIN)
    # What the member calls the machine. Only ever shown back to them, so that a
    # panel listing a connection names something they recognise.
    label = models.CharField(max_length=60, blank=True, default="")
    # The whole of the hook's authentication, which is why it is unique and why
    # a member can only replace it, never edit it into something memorable.
    secret = models.CharField(max_length=64, unique=True, default=new_secret, editable=False)
    # Stamped by the first event that arrives, never by the member.
    remote_user_id = models.CharField(max_length=64, blank=True, default="")
    # Kept beside the id purely so the panel can say who this paired with in
    # words: an account named by 32 hex characters tells a member nothing.
    remote_user_name = models.CharField(max_length=120, blank=True, default="")
    record_plays = models.BooleanField(default=True)
    record_marks = models.BooleanField(default=True)
    record_ratings = models.BooleanField(default=True)
    record_favourites = models.BooleanField(default=True)
    # --- A backfill, between the button and the worker that runs it ----------
    #
    # Where the member said their server is. Written by
    # :func:`connections.services.arm_backfill`, and cleared by
    # :func:`connections.services.finish_backfill` however the fetch went.
    pull_url = models.URLField(max_length=200, blank=True, default="")
    # The one credential this model ever holds, and the reason the class
    # docstring above says what it says. Cleared by
    # :func:`connections.services.spend_credentials` before the connector is
    # even built, so its life on disk is the queue's latency and no longer.
    pull_token = models.CharField(max_length=200, blank=True, default="")
    # Only ever filled when the member gave one, which is the case where the key
    # belongs to the whole server and so names no account by itself. Empty means
    # the token will be asked whose it is.
    pull_user_id = models.CharField(max_length=64, blank=True, default="")
    # --- A key the member never types ---------------------------------------
    #
    # Everything above assumes somebody able to make an API key, and on Jellyfin
    # that means an administrator: keys are made on a dashboard a plain account
    # cannot open at all. A member watching on somebody else's server has no way
    # to reach that page and no way to be given one. Quick Connect is the door
    # that is open to them — this server asks theirs for a code, they approve it
    # from a session they are already signed into, and an ordinary access token
    # comes back.
    #
    # The code is meant to be read: it is six characters, it is shown on the
    # page, and it opens nothing by itself. The secret is the opposite and is
    # kept under the same rule as the key above — it can be traded for a token
    # the moment the member approves, so it lives here for the minutes that takes
    # and is wiped by whoever spends it.
    pull_code = models.CharField(max_length=16, blank=True, default="")
    pull_secret = models.CharField(max_length=128, blank=True, default="")
    # When the code was asked for, which is what the panel reads to know whether
    # there is still any point showing it. Cleared when the code is spent, given
    # up on, or found to have lapsed.
    pull_code_at = models.DateTimeField(null=True, blank=True)
    # --- A code that travels the other way ----------------------------------
    #
    # Everything above is this server asking a member's server for a way in. This
    # is the opposite exchange and the one that needs nothing of the sort: their
    # media server is running a plugin of ours, and what it wants is to be told
    # where to post. So this side mints a short code, the member types it into
    # their own server's settings, and that server spends it here for the address
    # it should call.
    #
    # Which means nothing secret is ever typed by a member and nothing about
    # their server is ever typed either — and, unlike every road above, their
    # server never has to be reachable from here. That is the whole reason this
    # exists: a media server on a home network can post outward all day and
    # cannot be dialled at all.
    bind_code = models.CharField(max_length=16, blank=True, default="")
    # When it was minted, which is what says whether it is still worth typing.
    # Cleared when it is spent or when it lapses.
    bind_code_at = models.DateTimeField(null=True, blank=True)
    # --- Where the member reads this server themselves ----------------------
    #
    # The one address on this row that nothing here ever dials, which is why it
    # is judged by a guard of its own rather than by the one above it. Those are
    # somewhere to fetch a library from, and what travels there is a member's own
    # token, so they are refused unless they are https and answer nowhere inside
    # this network. This one is where a *browser* goes: a living-room address
    # over plain http more often than not, at a name no public resolver knows.
    # :func:`connections.browse.safe_browse_url` asks the only question that is
    # still worth asking of it — whether it is a scheme that navigates rather
    # than one that runs.
    #
    # Written by the member's own server when it spends a binding code, because
    # that exchange happens in their browser and the plugin reads the address off
    # the request it is answering. Nobody types what their own machine already
    # knows. It is also the whole of what says a button may be drawn: a
    # connection made with a key has no script on the far side to answer, so it
    # has no address here either.
    #
    # A plain char field and not a URL one: the validator behind that would
    # refuse half of what belongs here — a single-label host on a home network is
    # not a public name, and it is exactly what a member types.
    browse_url = models.CharField(max_length=200, blank=True, default="")
    # What the panel reads to say a fetch is on its way. Cleared by the worker's
    # ``finally`` however the fetch went, and read against a deadline for the case
    # a ``finally`` cannot cover: a worker killed outright runs nothing at all,
    # and a stamp nobody clears is a member watching a panel that says "fetching"
    # for ever with no button to press.
    pull_started_at = models.DateTimeField(null=True, blank=True)
    # Why the last fetch stopped, in the member's language, kept until the next
    # one is armed. The only thing they have to go on: the failure happens in a
    # worker, minutes after the page they pressed the button on was closed.
    pull_error = models.TextField(blank=True, default="")
    # When anything last arrived, whatever came of it. A connection that has gone
    # quiet looks exactly like one that was never wired up, and this is the only
    # thing that tells the two apart.
    last_event_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            # One per service per member, enforced here rather than in a view:
            # two connections to the same server would each pair with the same
            # remote account and write every viewing twice.
            models.UniqueConstraint(
                fields=["user", "service"], name="uniq_server_connection_per_service"
            ),
            # Two live codes that are the same string would be one code opening
            # two accounts, and the wrong one of the two at that. Vanishingly
            # unlikely and enforced anyway, because the failure is silent and
            # lands on a member who did nothing wrong. Conditional so that the
            # empty default — which is most rows, most of the time — does not
            # collide with itself.
            models.UniqueConstraint(
                fields=["bind_code"],
                condition=~models.Q(bind_code=""),
                name="uniq_live_bind_code",
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"MediaServerConnection<{self.service}:{self.user_id}>"

    @property
    def is_pulling(self) -> bool:
        """Whether a backfill is on its way to a worker or running in one.

        Read off the stamp rather than off a state column of its own, because
        there are only two states to be in and the stamp is the one that also
        says since when. A member looking at a panel that has claimed to be
        fetching for a while wants that second answer as much as the first.

        Which is why the stamp expires. Nothing in this project sweeps a table on
        a schedule, so an armed row that nobody comes back to would say "fetching"
        for the rest of the account's life — and a worker killed by a deploy or a
        memory limit never runs the ``finally`` that would have cleared it. Read
        against :data:`PULL_DEADLINE`, the same row answers the question a member
        is actually asking: not whether anything was ever started, but whether
        waiting is still the reasonable thing to do.
        """
        if self.pull_started_at is None:
            return False
        return timezone.now() - self.pull_started_at < PULL_DEADLINE

    @property
    def is_pairing(self) -> bool:
        """Whether a Quick Connect code is out and still worth typing.

        Read against the deadline for the same reason :attr:`is_pulling` is, and
        with a sharper edge: the far side is keeping its own clock, and a panel
        showing a code the member's server has already forgotten sends them to
        another machine to type something that will be refused. Better to say it
        has lapsed and offer another.
        """
        if self.pull_code_at is None:
            return False
        return timezone.now() - self.pull_code_at < CODE_DEADLINE

    @property
    def is_binding(self) -> bool:
        """Whether a binding code is out and still worth typing.

        Read against the deadline rather than cleared by a sweep, for the reason
        every other stamp here is: nothing in this project runs on a schedule, so
        a code nobody came back for would otherwise be displayed for the life of
        the account.
        """
        if self.bind_code_at is None:
            return False
        return timezone.now() - self.bind_code_at < BIND_DEADLINE

    @property
    def pull_went_quiet(self) -> bool:
        """Whether a fetch was asked for and then never said anything at all.

        Its own question because the panel owes two different sentences. A member
        who has never asked for anything is shown a form; one whose fetch died
        without leaving a reason has to be told that it did, or the form they are
        being handed back looks exactly like the one they already used.
        """
        return self.pull_started_at is not None and not self.is_pulling


class InboxEvent(models.Model):
    """A webhook as it arrived, written down before anybody has read it.

    The inbox pattern of :class:`~fedi.models.FediInboxActivity`: the view's only
    job is to store the body and answer, and everything that could be slow or
    wrong — parsing it, finding the title in this catalogue, writing the entry —
    happens afterwards in a task. A member's server retries a hook that failed
    and gives up on one that hung, so the request has to end well before this
    server has decided anything.

    ``summary`` and ``outcome`` are what the settings panel reads: what the event
    was about, and what was done with it or why it was passed over. They are
    sentences on the row rather than something derived from the body on the way
    to the page, because the case a member most needs explained is exactly the
    one where the body could not be understood.
    """

    RECEIVED = "received"
    PROCESSED = "processed"
    # Understood, and deliberately not written: an event this server does not act
    # on, or one a member switched off. Not a failure, and not worth a retry.
    IGNORED = "ignored"
    # Understood, and nothing here to attach it to — a title this catalogue does
    # not hold, or one whose numbers named nothing. The member can act on these,
    # which is why they are their own state rather than a kind of failure.
    UNRESOLVED = "unresolved"
    FAILED = "failed"
    # Translated, unlike the service names above: these are drawn on the panel
    # beside sentences the member reads in their own language, and a row saying
    # "Ignored" in the middle of French is a row that reads as a fault.
    STATUS_CHOICES = [
        (RECEIVED, _("Received")),
        (PROCESSED, _("Processed")),
        (IGNORED, _("Ignored")),
        (UNRESOLVED, _("Unresolved")),
        (FAILED, _("Failed")),
    ]

    connection = models.ForeignKey(
        MediaServerConnection, on_delete=models.CASCADE, related_name="events"
    )
    body = models.TextField()
    headers = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=RECEIVED)
    summary = models.CharField(max_length=255, blank=True, default="")
    outcome = models.CharField(max_length=255, blank=True, default="")
    # Why a title this catalogue knows waits for the member; blank when it is not known.
    held = models.CharField(max_length=10, choices=Held.choices, blank=True, default="")
    retry_count = models.PositiveIntegerField(default=0)
    # What a search of TMDB found under the name an unplaced title arrived with,
    # kept here because a page may not ask TMDB and a worker may.
    candidates = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [
            # How the panel reads this table: one connection's rows, narrowed to
            # the ones still waiting on somebody.
            models.Index(fields=["connection", "status"]),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"InboxEvent<{self.connection_id}:{self.status}>"


class TitleLink(models.Model):
    """What a member said a title on their media server is.

    Held per connection, because a link describes the files on one server: another
    server, even the same member's, can number the same series its own way. That is
    also why this is not a :class:`~tv.models.TvSourceNumbering` row, which every
    member's events would read.

    One of four things, and ``key`` says which: a film, an episode, a series named
    by nothing a catalogue can compare, or a whole season, which reaches an episode
    by adding ``offset`` to the number the server gives it.
    """

    connection = models.ForeignKey(
        MediaServerConnection, on_delete=models.CASCADE, related_name="links"
    )
    key = models.CharField(max_length=255)
    # Where the server files it, empty for a film. An episode's are what the next
    # one is suggested from.
    series_key = models.CharField(max_length=255, blank=True, default="")
    season_number = models.PositiveIntegerField(null=True, blank=True)
    episode_number = models.PositiveIntegerField(null=True, blank=True)
    movie = models.ForeignKey(
        "movies.Movie",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="title_links",
    )
    show = models.ForeignKey(
        "tv.TvShow", null=True, blank=True, on_delete=models.CASCADE, related_name="title_links"
    )
    season = models.ForeignKey(
        "tv.TvSeason", null=True, blank=True, on_delete=models.CASCADE, related_name="title_links"
    )
    episode = models.ForeignKey(
        "tv.TvEpisode", null=True, blank=True, on_delete=models.CASCADE, related_name="title_links"
    )
    offset = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "key"], name="uniq_title_link_per_connection"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        movie__isnull=False,
                        show__isnull=True,
                        season__isnull=True,
                        episode__isnull=True,
                    )
                    | models.Q(
                        movie__isnull=True,
                        show__isnull=False,
                        season__isnull=True,
                        episode__isnull=True,
                    )
                    | models.Q(
                        movie__isnull=True,
                        show__isnull=True,
                        season__isnull=False,
                        episode__isnull=True,
                    )
                    | models.Q(
                        movie__isnull=True,
                        show__isnull=True,
                        season__isnull=True,
                        episode__isnull=False,
                    )
                ),
                name="title_link_names_one_thing",
            ),
        ]

    def __str__(self):  # pragma: no cover - trivial
        return f"TitleLink<{self.connection_id}:{self.key}>"
