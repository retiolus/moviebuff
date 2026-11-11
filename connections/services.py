"""A member's connection to their own media server, and the one time this server dials it.

Everything in here starts on this side. A member on the Connections panel opens a
connection, rotates the secret in it, or asks their library for the decade that
happened before any of this was wired up — three gestures with nothing in common
except that a member began them. What their server volunteers afterwards, every
scrobble and mark and rating that arrives unasked, is the other half of the same
channel and lives in :mod:`connections.ingest`. The two share a row and not one
function: what this server dials and what merely arrives at it answer to
different deadlines and different dangers, and holding them apart is what keeps
either honest.

The direction decides more than which module a function sits in. A backfill is a
past somebody already lived, so it travels as a record and nobody's feed is told
about it — :func:`pull` earns that silence by handing the library to the import
pipeline, where :mod:`fedi.backfill` writes it without announcing it, rather than
writing the entries itself. An event arriving next door is what a member is
watching tonight and is published like anything else they log here. Same
connection, opposite ways, and only one of the two is news.

Dialling out is also the only thing on this server that needs a member's own
credential, which is why the backfill is four functions where it looks like one.
A fetch cannot happen in a request — it is fifty calls to an address this server
knows nothing about — and a key cannot be a task argument, because an argument is
a line in the broker and in everything that ever copies the broker. So the two
are prised apart: :func:`arm_backfill` leaves the key on the member's own row,
:func:`spend_credentials` lifts it off and wipes it before the connector is so
much as built, and :func:`finish_backfill` clears the rest however the fetch
ended. :class:`connections.models.MediaServerConnection` says why that row is the
least bad place for a credential to wait.
"""

from __future__ import annotations

import hashlib
import json
from io import BytesIO

from django.conf import settings
from django.utils import timezone

from connectors.jellyfin_connector import CONNECT_TIMEOUT, JellyfinConnector
from connectors.media_server import UnreachableServer
from imports.models import ImportJob
from imports.services import start

from .browse import safe_browse_url
from .models import BIND_DEADLINE, JELLYFIN, MediaServerConnection, new_bind_code, new_secret

# What the two Quick Connect calls made inside a member's own request are given,
# rather than the minute a library fetch is allowed. Everything else that leaves
# this server does so from a worker, and for good reason — but the whole worth of
# a code is that it appears while the member is looking at the page, and a member
# told to come back later for six characters has been given nothing. Two calls,
# each a few hundred bytes, with the shortest read this project uses anywhere.
HANDSHAKE_TIMEOUT = (CONNECT_TIMEOUT, 5)

# --- The connection itself --------------------------------------------------


def connect(user, *, service=JELLYFIN, label="") -> MediaServerConnection:
    """Return this member's connection to ``service``, opening one if they have none.

    Idempotent because the database already says so — one row per member per
    service — and a member pressing the button twice does not own two servers.
    Coming back to an existing connection rather than replacing it matters: the
    secret in it is in their plugin's configuration, and handing them a new one
    silently would stop the events without anything saying why.
    """
    return MediaServerConnection.objects.get_or_create(
        user=user, service=service, defaults={"label": label[:60]}
    )[0]


def regenerate(connection) -> MediaServerConnection:
    """Give the connection a new secret, and let the old address answer nobody.

    What a member does when the hook URL has been somewhere it should not have
    been — a screenshot, a paste into a support thread. There is nothing else to
    rotate, since that secret is the whole of the hook's authentication. Events
    stop arriving until they have pointed their media server at the new address,
    which is the honest cost of rotating and is the panel's to say.
    """
    connection.secret = new_secret()
    connection.save(update_fields=["secret", "updated_at"])
    return connection


# --- The one-shot backfill ---------------------------------------------------


class NothingArmed(Exception):
    """Raised when the credentials a backfill needed are not on the row any more.

    Not a failure, and above all not a failure to tell a member about. It says
    that somebody else already took what this run came for: the other half of a
    double press, or the copy of a job a broker handed back after the worker
    holding the first one died. There is one fetch either way, which is the
    answer, and the run that lost has nothing to write down and nothing to
    disarm — the run that won is still using the row.
    """


def arm_backfill(connection, *, base_url, token, remote_user_id="") -> None:
    """Put what a backfill needs on the member's own row, ready for a worker.

    Two rules meet here and neither of them bends. A fetch may not happen in a
    request — it is remote HTTP, up to fifty pages of it, with a minute's
    deadline that outlasts gunicorn's patience. And the member's key may not
    travel to the worker as a task argument, because a task argument is written
    to the broker, to whatever the broker persists to, and to whatever backs that
    up, none of which is theirs. So the two are separated: the task is handed a
    primary key, and the credential waits here for as long as the queue takes.

    Stamping the start is what makes the panel say a fetch is running. Clearing
    the last reason belongs to arming rather than to finishing, because that
    sentence is the whole of what a member has to go on between one attempt and
    the next: it stays on the row until they ask for another.
    """
    connection.pull_url = base_url
    connection.pull_token = token
    connection.pull_user_id = remote_user_id
    connection.pull_started_at = timezone.now()
    connection.pull_error = ""
    # A key typed in settles which road this fetch takes, so a code left lying
    # from an abandoned pairing goes now. :func:`_credentials_for` looks for a
    # secret before it looks for a key, and one left here would have the fetch
    # quietly ignore what the member just typed in favour of a code they gave up
    # on — the wrong account, in the case where the two are not the same person.
    connection.pull_code = ""
    connection.pull_secret = ""
    connection.pull_code_at = None
    connection.save(
        update_fields=[
            "pull_url",
            "pull_token",
            "pull_user_id",
            "pull_started_at",
            "pull_code",
            "pull_secret",
            "pull_code_at",
            "pull_error",
            "updated_at",
        ]
    )


def spend_credentials(connection) -> tuple[str, str, str]:
    """Take the armed credentials, wiping the key from the row in the same breath.

    Read and cleared together, before anything at all is dialled, so that the
    window in which a member's key exists on a disk ends where the network begins
    rather than where the fetch does. A run that then takes its full minute, or
    that dies half-way through, has nothing left to leak.

    Cleared by a conditional write rather than by a save, which is what makes
    "taken" mean taken by one caller. Two workers can hold this connection at
    once — a member double-pressing arms and queues twice, and a job handed back
    by a broker after a worker died is a second copy of a job that may still be
    running — and two that each read the key off their own copy of the row would
    each fetch the whole library and each file an import. The database settles it
    instead: whoever the update finds a key on is the one that has it, and the
    other is told there is nothing here to spend. The same shape as
    :func:`connections.ingest._claim`, and for the same reason.

    What stays behind until :func:`finish_backfill` is the address and the
    account, which are not credentials and which a failure has to be legible
    about: a member reading why their fetch stopped is owed the address it
    stopped at.
    """
    taken = (
        MediaServerConnection.objects.filter(pk=connection.pk)
        .exclude(pull_token="")
        .update(pull_token="", updated_at=timezone.now())
    )
    if not taken:
        raise NothingArmed
    credentials = (connection.pull_url, connection.pull_token, connection.pull_user_id)
    connection.pull_token = ""
    return credentials


def finish_backfill(connection, *, error="") -> None:
    """Take the armed state off the row, whichever way the fetch went.

    Called from a ``finally``, which is the point of it: a worker that died in
    the middle of a fetch has to leave a panel offering the button again rather
    than one claiming a fetch is still running that nothing is running. The key
    goes too, though :func:`spend_credentials` has normally taken it already —
    this is what covers the run that never got that far.

    Written through the queryset rather than through the instance so that a row
    which is no longer there is simply nothing to write to. A member watching a
    fetch that seems stuck can press Disconnect while it runs, and a ``save`` of
    named fields raises on a deleted row — from inside a ``finally``, where the
    exception it replaces is the one that says what actually went wrong.
    """
    connection.pull_url = ""
    connection.pull_token = ""
    connection.pull_user_id = ""
    connection.pull_started_at = None
    connection.pull_code = ""
    connection.pull_secret = ""
    connection.pull_code_at = None
    connection.pull_error = error
    MediaServerConnection.objects.filter(pk=connection.pk).update(
        pull_url="",
        pull_token="",
        pull_user_id="",
        pull_started_at=None,
        # The code goes with the rest of it. A fetch that has ended, however it
        # ended, leaves nothing for a member to type into another machine, and a
        # secret nobody is going to spend is a secret with no reason to be kept.
        pull_code="",
        pull_secret="",
        pull_code_at=None,
        pull_error=error,
        updated_at=timezone.now(),
    )


# --- A key a member never types ---------------------------------------------
#
# Everything above assumes a member who can make an API key, and on Jellyfin that
# means an administrator: keys are made on a dashboard a plain account cannot
# open. Somebody watching on a friend's server has no way to reach that page and
# no way to be handed one. Quick Connect is the door left open to them — this
# server asks theirs for a six-character code, they approve it from a session
# they are already signed into, and an ordinary access token comes back.
#
# Two of these three calls happen inside the member's own request, which the rest
# of this module refuses to do. The reason it is allowed here and not there is
# size, not principle: a library is fifty requests under a minute's deadline, and
# these are one request each, a few hundred bytes, under the shortest read this
# project uses. And the thing being bought is exactly the thing a worker cannot
# sell — a code that appears while the member is still looking at the page.

# What :func:`pairing_state` found when it asked the member's server.
PAIRING_WAITING = "waiting"
PAIRING_LAPSED = "lapsed"
PAIRING_READY = "ready"


def device_name() -> str:
    """What the member reads on the screen where they approve the request.

    This site's own domain rather than the software's name, because the question
    they are being asked is which MovieBuff is asking, and there is more than one
    of those. A member who runs a server of their own and reads an account on
    another has to be able to tell the two apart before they say yes.
    """
    return settings.DOMAIN_NAME


def device_id_for(connection) -> str:
    """A stable name for this connection among the devices a member can revoke.

    Stable so that pairing twice replaces one entry in their server's device list
    instead of littering it, and so that the id which opened a Quick Connect is
    the id that fetches afterwards — two ids are two devices, and the second one
    is a stranger to the token the first was given.

    Hashed rather than written out because there is no reason for a member's
    server to be told which row this is. It says nothing they need and it is one
    more piece of this server's insides sent somewhere it does not belong.
    """
    return hashlib.sha256(f"moviebuff-connection-{connection.pk}".encode()).hexdigest()[:32]


def _handshake(connection, base_url) -> JellyfinConnector:
    """A connector for the Quick Connect exchange: no token, and little patience."""
    return JellyfinConnector(
        base_url,
        device=device_name(),
        device_id=device_id_for(connection),
        timeout=HANDSHAKE_TIMEOUT,
    )


def open_pairing(connection, *, base_url) -> str:
    """Ask the member's server for a code, and keep what will be traded for it.

    The address is written down as the connector made of it rather than as it was
    typed, so that the fetch which follows dials the string that was judged. The
    last reason is cleared here for the same reason :func:`arm_backfill` clears
    it: that sentence belongs to the attempt before this one, and a member
    starting again is owed a clean page.
    """
    connector = _handshake(connection, base_url)
    opened = connector.open_quick_connect()
    connection.pull_url = connector.base_url
    connection.pull_code = str(opened.get("Code") or "")[:16]
    connection.pull_secret = str(opened.get("Secret") or "")[:128]
    connection.pull_code_at = timezone.now()
    connection.pull_error = ""
    connection.save(
        update_fields=[
            "pull_url",
            "pull_code",
            "pull_secret",
            "pull_code_at",
            "pull_error",
            "updated_at",
        ]
    )
    return connection.pull_code


def pairing_state(connection) -> str:
    """Ask the member's server whether they have approved the code yet.

    Asked rather than assumed, and asked before anything is spent. A member who
    presses this too early has to be told to go and approve it, not handed a
    failure; a member whose code ran out while they were looking for their phone
    has to be told that instead, because the remedy is a different one. The trade
    itself cannot tell those apart, and it is one-shot, so the question is put
    separately.
    """
    if not connection.pull_secret or not connection.is_pairing:
        return PAIRING_LAPSED
    state = _handshake(connection, connection.pull_url).quick_connect_state(connection.pull_secret)
    if state is None:
        # Their server has forgotten the request, which is what it does ten
        # minutes on. Our own deadline says the same thing; this is the half of
        # it that is true even when the two clocks disagree.
        return PAIRING_LAPSED
    return PAIRING_READY if state.get("Authenticated") else PAIRING_WAITING


def cancel_pairing(connection) -> None:
    """Forget a code, so a member who fumbled can start again without waiting.

    The address goes too. Nothing else on the row refers to it once there is no
    code to spend, and leaving it would have the next attempt begin at an address
    the member may have been in the middle of correcting.
    """
    connection.pull_url = ""
    connection.pull_code = ""
    connection.pull_secret = ""
    connection.pull_code_at = None
    connection.save(
        update_fields=["pull_url", "pull_code", "pull_secret", "pull_code_at", "updated_at"]
    )


def spend_pairing(connection) -> tuple[str, str]:
    """Take the armed secret, wiping it from the row in the same breath.

    The same conditional write as :func:`spend_credentials`, for the same reason
    and with one of its own. Two workers each reading the secret off their own
    copy of the row would each try to trade it, and the server hands the token to
    whichever arrives first and refuses the other outright — so the loser would
    report a failed fetch while the winner was busy running one.
    """
    taken = (
        MediaServerConnection.objects.filter(pk=connection.pk)
        .exclude(pull_secret="")
        .update(pull_secret="", updated_at=timezone.now())
    )
    if not taken:
        raise NothingArmed
    armed = (connection.pull_url, connection.pull_secret)
    connection.pull_secret = ""
    return armed


def open_binding(connection) -> str:
    """Mint the code a member carries to their own media server, and return it.

    Minted fresh every time rather than reissued, so that a code read off a page
    left open yesterday cannot still be spent. Retried on collision because the
    column is unique among live codes: two members holding the same string would
    be one code opening the wrong account, which is worth three attempts to avoid
    even at odds nobody will ever meet.

    An empty string comes back when even that failed, which is not a race and not
    a member's doing — it is eight hundred billion codes having collided three
    times running, or the column having stopped being what it says it is. The
    caller says so plainly rather than raising, because there is nothing here for
    anybody to fix and trying again is the whole of the advice.
    """
    for _attempt in range(3):
        code = new_bind_code()
        taken = MediaServerConnection.objects.filter(bind_code=code).exists()
        if taken:
            continue
        MediaServerConnection.objects.filter(pk=connection.pk).update(
            bind_code=code, bind_code_at=timezone.now(), updated_at=timezone.now()
        )
        connection.bind_code = code
        connection.bind_code_at = timezone.now()
        return code
    return ""


def drop_binding(connection) -> None:
    """Forget a code the member is no longer going to type."""
    MediaServerConnection.objects.filter(pk=connection.pk).update(
        bind_code="", bind_code_at=None, updated_at=timezone.now()
    )
    connection.bind_code = ""
    connection.bind_code_at = None


def spend_binding(code, *, remote_user_id="", remote_user_name="", browse_url=""):
    """Trade a code for the connection it belongs to, once and never twice.

    The burning is a conditional update rather than a read and a save, and that
    is the whole of what makes a code single-use. Two servers spending the same
    string at the same moment both find the row; only one of them changes it, and
    the other is told the code is unknown — which by then it is.

    The account on the far side is written here as well, because binding is what
    pairing means on this road: the member has just said, from inside their own
    media server, that this account is theirs. Every event arriving afterwards
    that names a different one is refused, which is what stops a flatmate's
    evening landing on these shelves.

    So is the address the member's server was reached at, which only this road
    ever learns: the binding is pressed in their own browser, so their server can
    read off the request the very address they use to watch on it — one nobody
    could be asked to type reliably, and one no address kept here for fetching is
    a substitute for. It is judged before it is written, because what arrives
    here arrives from a caller whose whole authentication is eight characters,
    and what is done with it later is to draw it into a link on their page.
    """
    code = (code or "").strip().upper()
    if not code:
        return None
    fresh = timezone.now() - BIND_DEADLINE
    connection = MediaServerConnection.objects.filter(
        bind_code=code, bind_code_at__gte=fresh
    ).first()
    if connection is None:
        return None
    # Only ever written when there is something to write. An older plugin says
    # nothing about where it was reached, and a binding from one of those must
    # not quietly take away an address the member corrected by hand — which is
    # what an unconditional write of an empty string would do.
    address = safe_browse_url(browse_url)
    burned = MediaServerConnection.objects.filter(pk=connection.pk, bind_code=code).update(
        bind_code="",
        bind_code_at=None,
        remote_user_id=str(remote_user_id or "")[:64],
        remote_user_name=str(remote_user_name or "")[:120],
        **({"browse_url": address} if address else {}),
        updated_at=timezone.now(),
    )
    if not burned:
        return None
    connection.refresh_from_db()
    return connection


def arm_fetch(connection) -> None:
    """Say a fetch is on its way, on the road that has no key to arm.

    What :func:`arm_backfill` does for a typed key, minus the key: an approved
    code leaves nothing for the member to hand over, so all this writes is the
    stamp the panel reads and a clean slate where the last reason was. The secret
    stays exactly where it is, to be claimed by the worker that is about to spend
    it — the token it becomes is never written to this row at all.

    The code goes, though. It has been approved, it cannot be approved twice, and
    a panel still offering it would be offering a member six characters that
    their own server has already finished with.
    """
    connection.pull_started_at = timezone.now()
    connection.pull_code = ""
    connection.pull_code_at = None
    connection.pull_error = ""
    connection.save(
        update_fields=["pull_started_at", "pull_code", "pull_code_at", "pull_error", "updated_at"]
    )


def _credentials_for(connection) -> tuple[str, str, str, bool]:
    """What will open this member's library, and whether it is ours to hand back.

    Two ways in, and the difference outlives the fetch. A key a member typed is
    theirs — made once, reused, revoked by them when they choose. A token taken
    through Quick Connect is a session *this* server opened, and one that goes on
    standing in their device list after the import unless somebody ends it. The
    flag is that difference, settled once here so that nothing downstream has to
    guess which kind of thing it is holding.

    Note what the second way never does: the token is claimed in the worker that
    is about to use it and is not written down at all. The key path cannot manage
    that — a typed key has to wait somewhere between the button and the worker —
    but a code can, because what waits on the row is a secret that opens nothing
    until the member has said so from inside their own server.
    """
    if connection.pull_secret:
        base_url, secret = spend_pairing(connection)
        token, remote_user_id = _handshake(connection, base_url).claim_quick_connect(secret)
        return base_url, token, remote_user_id, True
    base_url, token, remote_user_id = spend_credentials(connection)
    return base_url, token, remote_user_id, False


def pull(connection) -> ImportJob:
    """Read a member's whole library once, and file it as an import to review.

    The other half of the channel, and the only half that ever calls out. It has
    to exist because a webhook can only say what happens next: a library built up
    over ten years says nothing to anybody until it is asked, and marking a decade
    by hand is not an answer.

    What comes back is wrapped exactly as a media server's own reply is shaped and
    handed to the import pipeline, so a backfill is read, matched, reviewed and
    written by the code that already does all four — including the promise that an
    import fills gaps and replaces nothing, and the silence that keeps ten years
    of viewings out of every follower's feed.

    The address and the key are not arguments, and that is deliberate. They were
    written onto the connection by :func:`arm_backfill` when the member pressed
    the button, and :func:`spend_credentials` lifts them off it here — wiping the
    key before the connector is so much as built, so that nothing is dialled while
    it is still on a disk. Anything raised from here is left to reach
    :func:`connections.tasks.pull_library`, which is the only caller and whose
    business it is to write the reason down in the member's language: by then
    there is no request left to say it in.
    """
    if connection.service != JELLYFIN:
        # The one thing here that is still written for one kind of server, and
        # so the one place a second kind must not arrive at by accident. What
        # follows reads a Jellyfin's answer — an account under ``Id``, a star
        # under ``UserData``, a library wrapped in ``Items`` — and files what
        # comes back as a Jellyfin export. Pointed at anything else it would not
        # fail: it would file somebody's library under the wrong reader and
        # write the wrong viewings. Which kinds can be asked at all is settled a
        # step earlier, by :data:`connections.forms.PULL_FORMS`; this is what
        # catches the day those two stop agreeing. Giving another kind a fetch
        # means a connector of its own here, not a branch inside this one.
        raise UnreachableServer(
            "This server does not know how to read a library from that kind of media server."
        )
    base_url, token, remote_user_id, borrowed = _credentials_for(connection)
    connector = JellyfinConnector(
        base_url, token, device=device_name(), device_id=device_id_for(connection)
    )
    try:
        if not remote_user_id:
            # The token already implies whose library this is, and a member need
            # not know their own user id to be asked for theirs.
            remote_user_id = str((connector.whoami() or {}).get("Id") or "")
        if not remote_user_id:
            raise UnreachableServer(
                "Your media server did not say which account that token belongs to, "
                "so give the user id shown on its dashboard."
            )
        library = connector.library(remote_user_id)
    finally:
        if borrowed:
            # A session this server opened, so it is this server's to close —
            # however the fetch went. Leaving it standing would mean a one-off
            # import that quietly left a way in behind it, which is the thing
            # Quick Connect is supposed to be better than.
            connector.sign_out()
    # The one switch a backfill has to read, and the only place any of them can
    # be: a favourite is invisible to the live half — the plugin says nothing at
    # all when one is starred — so this is where that switch either means
    # something or means nothing.
    if not connection.record_favourites:
        _drop_favourites(library)
    # Wrapped the way the server itself answers, because the reader downstream
    # reads that same shape out of a file a member saved from their browser. One
    # shape read one way is what keeps the two roads to it honest.
    payload = json.dumps({"Items": library}).encode("utf-8")
    return start(connection.user, JELLYFIN, BytesIO(payload), filename="jellyfin-library.json")


def _drop_favourites(library) -> None:
    """Take the stars off a library before it is read, leaving everything else.

    Struck out here rather than filtered downstream, because the reader is the
    same one that reads a file a member saved out of their own browser, and it
    has no business knowing which of the two roads it is on. What a star means
    there — an intention, and so a place on the watchlist — is settled in
    :mod:`imports.sources.jellyfin`; what is settled here is only whether it was
    ever said.
    """
    for item in library:
        data = item.get("UserData")
        if isinstance(data, dict):
            data.pop("IsFavorite", None)
