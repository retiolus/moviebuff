import os

from celery import Celery
from django.conf import settings

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "moviebuff.settings")

app = Celery("moviebuff")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

# What reads from a peer on this server's own initiative, however slowly that peer
# answers. Not the inbox or a delivery, which read a key or an inbox as part of their
# work, and which this queue exists to keep from waiting. ``read_peer_lists`` dials
# nobody and is here all the same: a claim lasts ten minutes, so a sweep running ahead
# of the reads it queued would see them lapse, and claim an honest list anew at the
# tail each time it nears the head.
PEER_READS = frozenset(
    {
        "fedi.tasks.fetch_answered_note_task",
        "fedi.tasks.fetch_thread_task",
        "fedi.tasks.file_held_entry_task",
        "fedi.tasks.read_peer_lists",
        "fedi.tasks.read_remote_list_task",
        "fedi.tasks.refresh_due_remotes",
        "fedi.tasks.refresh_remote_states",
        "fedi.tasks.sync_remote_actor_task",
    }
)


def route_peer_reads(name: str, args, kwargs, options, task=None, **rest) -> dict | None:
    """Send a read from a peer to the queue named for those, when one is.

    Asked of each message as it is sent (``CELERY_TASK_ROUTES``), and ``None`` leaves
    it on the default queue.
    """
    queue = settings.CELERY_PEER_READS_QUEUE
    return {"queue": queue} if queue and name in PEER_READS else None
