"""What the users app does on a clock."""

from __future__ import annotations

from celery import shared_task
from django.contrib.auth import get_user_model

from .services import expire_sign_ups
from .services_endings import drop_old_origins
from .two_factor import end_other_sessions, forget_old_wrong_codes


@shared_task
def expire_unanswered_sign_ups() -> int:
    """Drop the sign-ups left unanswered for too long; see :func:`expire_sign_ups`."""
    return expire_sign_ups()


@shared_task
def end_other_sessions_again(user_id: int, keep: str | None) -> int:
    """Sweep a member's other sessions once more, a minute after the second step went on.

    A sign-in already under way when it went on is saved only as its request
    ends, after the first sweep has passed it by. Sessions that passed the second
    step since are the member's own and stay, whatever their key has become.
    """
    user = get_user_model().objects.filter(pk=user_id).first()
    if user is None:
        return 0
    return end_other_sessions(user, keep=keep, spare_verified=True)


@shared_task
def forget_wrong_codes() -> int:
    """Delete wrong two-step codes past the day they count for."""
    return forget_old_wrong_codes()


@shared_task
def forget_old_origins() -> int:
    """Delete the account origins kept past their year; see :func:`drop_old_origins`."""
    return drop_old_origins()
