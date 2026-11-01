"""What the moderation app does on a clock."""

from celery import shared_task

from .services.log import anonymise_old_actions


@shared_task
def anonymise_old_moderation_log() -> int:
    """Strip who and to whom from log lines past the retention period."""
    return anonymise_old_actions()
