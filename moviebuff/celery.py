import os

from celery import Celery
from celery.signals import task_failure, task_postrun
from django.conf import settings

from .task_runs import on_task_failure, on_task_postrun

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "moviebuff.settings")

app = Celery("moviebuff")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

# The failure signal comes first and the post-run one, with the final state, has the last word.
task_failure.connect(on_task_failure)
task_postrun.connect(on_task_postrun)

# Reads from a peer on this server's initiative, kept off the inbox and deliveries' queue.
# ``read_peer_lists`` dials nobody but is here: a sweep ahead of its reads would see claims lapse.
PEER_READS = frozenset(
    {
        "fedi.tasks.fetch_answered_note_task",
        "fedi.tasks.fetch_thread_task",
        "fedi.tasks.learn_accounts",
        "fedi.tasks.file_held_entry_task",
        "fedi.tasks.read_peer_lists",
        "fedi.tasks.read_remote_list_task",
        "fedi.tasks.refresh_due_remotes",
        "fedi.tasks.refresh_remote_states",
        "fedi.tasks.sync_remote_actor_task",
    }
)


def route_peer_reads(name: str, args, kwargs, options, task=None, **rest) -> dict | None:
    """Route a read from a peer to its own queue when one is set; ``None`` keeps the default."""
    queue = settings.CELERY_PEER_READS_QUEUE
    return {"queue": queue} if queue and name in PEER_READS else None
