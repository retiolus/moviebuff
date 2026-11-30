"""When the catalogue reads a title, queue a Wikidata lookup for it."""

from django.core.cache import cache
from django.db import transaction
from django.dispatch import receiver

from connectors.wikidata_connector import BATCH
from moviebuff.logs import log_evt
from moviebuff.wikidata_ids import is_due
from movies.services import movie_read
from tv.services.catalogue import show_read

# At most one short run a minute: an import catalogues hundreds at once, and what is not reached
# stays due.
SOON = 60
_SOON_KEY = "wikidata:soon"


@receiver(movie_read)
def look_up_movie_soon(sender, movie, **kwargs):
    if is_due(movie):
        _soon()


@receiver(show_read)
def look_up_show_soon(sender, show, **kwargs):
    if is_due(show):
        _soon()


def _soon():
    if cache.add(_SOON_KEY, 1, SOON):
        transaction.on_commit(_enqueue)


def _enqueue() -> None:
    """Hand the run to the broker, or say in the log that there was none.

    This fires inline in a page without ``ATOMIC_REQUESTS``: a down broker must not raise out of it.
    """
    from moviebuff.tasks import sweep_wikidata_ids

    try:
        sweep_wikidata_ids.apply_async(kwargs={"limit": BATCH}, countdown=SOON)
    except Exception as exc:  # pragma: no cover - broker outage
        cache.delete(_SOON_KEY)
        log_evt("wikidata.enqueue.failed", error_class=type(exc).__name__, error_msg=str(exc))
