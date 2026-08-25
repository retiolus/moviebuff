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
writing the marks itself. An event arriving next door is what a member is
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

import json
from io import BytesIO

from django.utils import timezone

from connectors.jellyfin_connector import JellyfinConnector, UnreachableServer
from imports.models import ImportJob
from imports.services import start

from .models import JELLYFIN, MediaServerConnection, new_secret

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
    connection.save(
        update_fields=[
            "pull_url",
            "pull_token",
            "pull_user_id",
            "pull_started_at",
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
    connection.pull_error = error
    MediaServerConnection.objects.filter(pk=connection.pk).update(
        pull_url="",
        pull_token="",
        pull_user_id="",
        pull_started_at=None,
        pull_error=error,
        updated_at=timezone.now(),
    )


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
    base_url, token, remote_user_id = spend_credentials(connection)
    connector = JellyfinConnector(base_url, token)
    if not remote_user_id:
        # The token already implies whose library this is, and a member need not
        # know their own user id to be asked for theirs.
        remote_user_id = str((connector.whoami() or {}).get("Id") or "")
    if not remote_user_id:
        raise UnreachableServer(
            "Your media server did not say which account that token belongs to, "
            "so give the user id shown on its dashboard."
        )
    library = connector.library(remote_user_id)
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
