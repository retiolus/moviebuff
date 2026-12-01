"""The usage figures a NodeInfo document gives of this server."""

from __future__ import annotations

from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.db.models import Count, Q, QuerySet

from fedi.audience import Visibility
from fedi.models import FediActivity
from fedi.services.topic import CARRIES_A_POST
from moviebuff.time_zones import server_day
from users.models import HIDDEN_RESTRICTIONS

ACTIVE_MONTH = timedelta(days=30)
ACTIVE_HALFYEAR = timedelta(days=180)


def counted_members() -> QuerySet:
    """The accounts a server announces: usable, neither suspended nor awaiting their erasure."""
    return (
        get_user_model()
        .objects.filter(is_active=True)
        .exclude(userprofile__restriction__in=HIDDEN_RESTRICTIONS)
    )


def nodeinfo_usage(now: datetime) -> dict:
    """Return NodeInfo's ``usage``: members, those who used the site lately, what they posted."""
    members = counted_members()

    def since(period: timedelta):
        return server_day(now - period)

    users = members.aggregate(
        total=Count("pk"),
        activeMonth=Count("pk", filter=Q(userprofile__last_seen_on__gte=since(ACTIVE_MONTH))),
        activeHalfyear=Count("pk", filter=Q(userprofile__last_seen_on__gte=since(ACTIVE_HALFYEAR))),
    )
    # An edit rewrites its post's row as the Update; a post kept to its author never leaves here.
    local_posts = (
        FediActivity.objects.filter(
            type__in=CARRIES_A_POST,
            payload__object__type="Note",
            deleted_at__isnull=True,
            actor__user__in=members,
        )
        .exclude(visibility=Visibility.DIRECT)
        .count()
    )
    return {"users": users, "localPosts": local_posts}
