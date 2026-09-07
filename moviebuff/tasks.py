"""Work the site queues for itself, out of band.

One task so far: bringing the dates a member's release calendar reads up to
date, behind them, once they have opened it. It is deliberately not the page's
job — a page that fetches is a page that waits on TMDB.
"""

from celery import shared_task
from django.contrib.auth import get_user_model

from moviebuff.calendar_freshness import warm


@shared_task
def warm_calendar_for(user_id, limit):
    """Ask TMDB about the dates on one member's shelves that are due."""
    user = get_user_model().objects.filter(pk=user_id).first()
    if user is None:
        return {}
    return warm(limit=limit, user=user)
