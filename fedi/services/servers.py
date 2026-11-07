"""Other servers as this one knows them: when they were seen, what they run, whether they answer.

Deliveries to a server that has failed on enough distinct days stop, as
Mastodon and Misskey stop them: retrying a server that is gone costs a worker
every few minutes for ever. They start again as soon as a delivery to it goes
through, or it sends something here that checks out, unless a moderator
stopped them by hand.
"""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone

from fedi.models import FediServer, server_of
from moviebuff.logs import log_evt

# Distinct days with a failed delivery after which deliveries stop.
FAILING_DAYS_TO_PAUSE = 7
# How many failing days a row keeps: past the threshold, more say nothing.
FAILING_DAYS_KEPT = 14
# How often a server's last sighting is written: to the hour is close enough to
# say whether it is alive, and a busy server sends many activities an hour.
SEEN_EVERY = timedelta(hours=1)
# How long the list of servers deliveries skip is trusted; a change forgets it.
PAUSED_FOR = 60

PAUSED_KEY = "fedi:servers-paused"
KNOWN_KEY = "fedi:server-known:{host}"
SEEN_KEY = "fedi:server-seen:{host}"
CLEAN_KEY = "fedi:server-clean:{host}"
# How long a server found with no failure is trusted to have none.
CLEAN_FOR = 600
# Statuses that say the server is there and answering, if not to our liking:
# what a delivery that will never succeed looks like, not one that may.
UNANSWERED = frozenset({401, 408, 429})


def noticed(host: str) -> None:
    """Keep a row for ``host``, dated the first time this server hears of it. Never this one."""
    if not host or host == server_of(settings.ACTIVITYPUB_DOMAIN):
        return
    if cache.get(KNOWN_KEY.format(host=host)):
        return
    try:
        with transaction.atomic():
            FediServer.objects.get_or_create(host=host)
    except IntegrityError:
        # Two workers noticing the same server at once: the other one kept it.
        pass
    # Once committed: a row rolled back with its transaction is not known.
    transaction.on_commit(lambda: cache.set(KNOWN_KEY.format(host=host), True, 24 * 3600))


def heard_from(address: str) -> None:
    """Note that the server at ``address`` sent something here that checked out.

    Proof it is alive: a pause its failures earned is lifted, as Mastodon lifts
    it when an account of an unavailable server reaches it.
    """
    host = server_of(address)
    if not host or cache.get(SEEN_KEY.format(host=host)):
        return
    noticed(host)
    now = timezone.now()
    FediServer.objects.filter(host=host).update(last_seen_at=now)
    cache.set(SEEN_KEY.format(host=host), True, int(SEEN_EVERY.total_seconds()))
    _answered(host)


def fetched_from(url: str) -> None:
    """Note that the server at ``url`` answered a fetch: alive, whatever its deliveries said.

    Only ever a success: a fetch that fails says less about a server than a
    delivery does, and is not counted against it.
    """
    host = server_of(url)
    if host and _default_port(url):
        _answered(host)


def _default_port(url: str) -> bool:
    """Whether ``url`` is on its server's https port: anything else is not that server's inbox.

    A remote account names its own inbox, on whatever host and port it likes;
    one that names another server's host on a closed port is not to get that
    server's deliveries stopped.
    """
    try:
        return urlsplit(url).port in (None, 443)
    except ValueError:
        return False


def delivery_answered(url: str, status: int | None) -> None:
    """Count one delivery to the server at ``url``: through, or failed for the day.

    ``status`` is the HTTP status it answered, or ``None`` for no answer.
    """
    host = server_of(url)
    if not host or not _default_port(url):
        return
    if status is not None and status < 500 and status not in UNANSWERED:
        _answered(host)
        return
    _failed(host)


def _answered(host: str) -> None:
    """Forget ``host``'s failures and lift a pause they earned: the database decides.

    A short-lived mark that it is clean spares the two updates on the deliveries
    that follow; losing it costs two updates, never a pause that stays.
    """
    if cache.get(CLEAN_KEY.format(host=host)):
        return
    lifted = FediServer.objects.filter(host=host, paused_by_hand=False).exclude(
        delivery_paused_at=None
    )
    if lifted.update(delivery_paused_at=None):
        log_evt("server.delivery.resumed", host=host, by_hand=False)
        cache.delete(PAUSED_KEY)
    FediServer.objects.filter(host=host).exclude(failure_days=[]).update(failure_days=[])
    cache.set(CLEAN_KEY.format(host=host), True, CLEAN_FOR)


@transaction.atomic
def _failed(host: str) -> None:
    noticed(host)
    server = FediServer.objects.select_for_update().filter(host=host).first()
    if server is None:
        return
    today = timezone.localdate().isoformat()
    cache.delete(CLEAN_KEY.format(host=host))
    if today in server.failure_days:
        return
    server.failure_days = [*server.failure_days, today][-FAILING_DAYS_KEPT:]
    fields = ["failure_days"]
    if len(server.failure_days) >= FAILING_DAYS_TO_PAUSE and not server.delivery_paused:
        server.delivery_paused_at = timezone.now()
        fields.append("delivery_paused_at")
        log_evt("server.delivery.paused", host=host, days=len(server.failure_days))
        transaction.on_commit(lambda: cache.delete(PAUSED_KEY))
    server.save(update_fields=fields)


def paused_servers() -> frozenset[str]:
    """The servers deliveries skip, read once and held in the cache."""
    known = cache.get(PAUSED_KEY)
    if known is None:
        known = frozenset(
            FediServer.objects.exclude(delivery_paused_at=None).values_list("host", flat=True)
        )
        cache.set(PAUSED_KEY, known, PAUSED_FOR)
    return known


def delivery_paused(url: str) -> bool:
    return server_of(url) in paused_servers()


@transaction.atomic
def stop_delivery(host: str) -> bool:
    """Stop deliveries to ``host`` until a moderator restarts them. Returns whether it changed."""
    noticed(host)
    stopped = (
        FediServer.objects.filter(host=host)
        .exclude(delivery_paused_at__isnull=False, paused_by_hand=True)
        .update(delivery_paused_at=timezone.now(), paused_by_hand=True)
    )
    transaction.on_commit(lambda: cache.delete(PAUSED_KEY))
    if stopped:
        log_evt("server.delivery.paused", host=host, by_hand=True)
    return bool(stopped)


@transaction.atomic
def restart_delivery(host: str) -> bool:
    """Deliver to ``host`` again, its failures forgotten. Returns whether it was paused."""
    restarted = (
        FediServer.objects.filter(host=host)
        .exclude(delivery_paused_at=None)
        .update(delivery_paused_at=None, paused_by_hand=False, failure_days=[])
    )
    transaction.on_commit(lambda: cache.delete_many([PAUSED_KEY, CLEAN_KEY.format(host=host)]))
    if restarted:
        log_evt("server.delivery.resumed", host=host, by_hand=True)
    return bool(restarted)


def software_read(host: str, document: dict) -> None:
    """Keep what a server's NodeInfo says it runs, read whenever it is fetched."""
    software = document.get("software") if isinstance(document, dict) else None
    if not host or not isinstance(software, dict):
        return
    name, version = software.get("name"), software.get("version")
    noticed(host)
    FediServer.objects.filter(host=host).update(
        software=name[:64] if isinstance(name, str) else "",
        version=version[:64] if isinstance(version, str) else "",
        software_read_at=timezone.now(),
    )
