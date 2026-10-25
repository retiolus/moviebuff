"""What the users app does on a clock."""

from __future__ import annotations

from celery import shared_task

from .services import expire_sign_ups


@shared_task
def expire_unanswered_sign_ups() -> int:
    """Drop the sign-ups left unanswered for too long; see :func:`expire_sign_ups`."""
    return expire_sign_ups()
