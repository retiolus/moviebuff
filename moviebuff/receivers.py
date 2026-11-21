"""What the project package does when the catalogue says it has read a title.

Neither catalogue app knows Wikidata is asked about anything: each says what it
read, and a title that is due is looked up a minute later, together with any
other title read in that minute, in one query.
"""

from django.core.cache import cache
from django.db import transaction
from django.dispatch import receiver

from connectors.wikidata_connector import BATCH
from moviebuff.logs import log_evt
from moviebuff.wikidata_ids import is_due
from movies.services import movie_read
from tv.services.catalogue import show_read

# At most one short run queued a minute, however many titles are read in it: an
# import catalogues hundreds at once, and a batch of each kind is what one query
# carries. What a run does not reach is due for the next one, or the night's.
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

    Without ``ATOMIC_REQUESTS`` this fires inline, inside whatever read the
    title — a page among them — so a broker that is down must not raise out of
    it. The key goes with the failure, so the next read tries again.
    """
    from moviebuff.tasks import sweep_wikidata_ids

    try:
        sweep_wikidata_ids.apply_async(kwargs={"limit": BATCH}, countdown=SOON)
    except Exception as exc:  # pragma: no cover - broker outage
        cache.delete(_SOON_KEY)
        log_evt("wikidata.enqueue.failed", error_class=type(exc).__name__, error_msg=str(exc))
