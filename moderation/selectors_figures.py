"""The Figures tab: what happened in a period, beside the one before; cached ten minutes.

A query per table whatever the period; nothing in it concerns the asker.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import Count, Q
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediLike,
    FediReaction,
    FediRemoteActivity,
    FediRemoteActor,
    FediReport,
    FediServer,
    FediShare,
)
from lists.models import List
from moviebuff.viewings import SOURCE_MANUAL
from movies.models import Watched
from tv.models import TvWatch
from users.models import Restriction, SignUpRequest

from .models import AccountDecision, Appeal, DecisionKind

PERIODS = (7, 30, 90)
DEFAULT_PERIOD = 30
CACHE_SECONDS = 600


@dataclass(frozen=True)
class Figure:
    current: int
    previous: int

    @property
    def difference(self) -> int:
        return self.current - self.previous

    def __add__(self, other: "Figure") -> "Figure":
        return Figure(self.current + other.current, self.previous + other.previous)


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime
    previous_start: datetime


def period_of(raw: str) -> int:
    """Return the number of days asked for, or the default when it is not one offered."""
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_PERIOD
    return days if days in PERIODS else DEFAULT_PERIOD


def _in(field: str, start: datetime, end: datetime | None, *, closed: bool = True) -> Q:
    lower = Q(**{f"{field}__gte": start})
    if end is None:
        return lower
    return lower & Q(**{f"{field}__lte" if closed else f"{field}__lt": end})


def _aggregates(columns: dict[str, str], window: Window) -> tuple[Q, dict]:
    """Return the ``WHERE`` reaching both periods and a pair of conditional counts per column."""
    where = Q()
    counts = {}
    for name, field in columns.items():
        where |= _in(field, window.previous_start, window.end)
        counts[f"{name}_current"] = Count("pk", filter=_in(field, window.start, window.end))
        counts[f"{name}_previous"] = Count(
            "pk", filter=_in(field, window.previous_start, window.start, closed=False)
        )
    return where, counts


def _counted(queryset, columns: dict[str, str], window: Window) -> dict[str, Figure]:
    """Count ``queryset`` by each column's date, for the period and the one before it."""
    where, counts = _aggregates(columns, window)
    found = queryset.filter(where).aggregate(**counts)
    return {name: Figure(found[f"{name}_current"], found[f"{name}_previous"]) for name in columns}


def _one(queryset, field: str, window: Window) -> Figure:
    return _counted(queryset, {"n": field}, window)["n"]


def _decisions(window: Window) -> list[tuple[str, Figure]]:
    where, counts = _aggregates({"n": "created_at"}, window)
    rows = (
        AccountDecision.objects.filter(where)
        .order_by()
        .values("kind")
        .annotate(current=counts["n_current"], previous=counts["n_previous"])
    )
    found = {row["kind"]: Figure(row["current"], row["previous"]) for row in rows}
    return [(kind, found.get(kind, Figure(0, 0))) for kind in DecisionKind.values]


def figures_for(days: int) -> dict:
    """Return each figure of the last ``days`` days beside the ``days`` before, by key.

    ``decisions`` is a list of ``(kind, figure)``; every other value a :class:`Figure`.
    """
    key = f"moderation:figures:{days}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    end = timezone.now()
    start = end - timedelta(days=days)
    window = Window(start=start, end=end, previous_start=start - timedelta(days=days))
    members = _counted(
        get_user_model().objects.exclude(userprofile__restriction=Restriction.GUEST),
        {"new_members": "date_joined", "active_members": "last_login"},
        window,
    )
    reports = _counted(
        FediReport.objects.all(),
        {"reports_opened": "created_at", "reports_closed": "resolved_at"},
        window,
    )
    posts_sent = FediActivity.objects.filter(
        type="Create", payload__object__type="Note", backfilled=False
    )
    # What a member wrote down: an import or a media server's scrobbles arrive by the
    # thousand at once, and marking a season sweeps in one row per episode.
    logged_here_films = Watched.all_viewings.filter(source=SOURCE_MANUAL)
    logged_here_tv = TvWatch.all_viewings.filter(source=SOURCE_MANUAL, swept_by__isnull=True)
    figures = {
        **members,
        "sign_up_requests": _one(SignUpRequest.objects.all(), "created_at", window),
        "entries": _one(logged_here_films, "created_at", window)
        + _one(logged_here_tv, "created_at", window),
        "lists": _one(
            List.objects.exclude(owner__userprofile__restriction=Restriction.GUEST),
            "created_at",
            window,
        ),
        "posts_sent": _one(posts_sent, "created_at", window),
        "posts_received": _one(
            FediRemoteActivity.objects.filter(type="Create"), "published_at", window
        ),
        "reactions_given": _one(FediReaction.objects.all(), "created_at", window),
        "reactions_received": _one(FediLike.objects.all(), "created_at", window)
        + _one(FediShare.objects.all(), "created_at", window),
        **reports,
        "appeals": _one(Appeal.objects.all(), "created_at", window),
        "servers": _one(FediServer.objects.all(), "first_seen_at", window),
        "remote_accounts": _one(FediRemoteActor.objects.all(), "created_at", window),
        "decisions": _decisions(window),
    }
    cache.set(key, figures, CACHE_SECONDS)
    return figures
