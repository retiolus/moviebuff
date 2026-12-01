from __future__ import annotations

from django.contrib.auth.base_user import AbstractBaseUser
from django.db.models import Q

from ..models import TvProgress, TvWatch, container_field
from .notes import said
from .progress import recompute_progress


def restamp_the_sweep(user: AbstractBaseUser, viewing: TvWatch | None) -> None:
    """Give what a viewing swept in the viewing's own visibility, and recount.

    An episode that published a note of its own keeps its audience.
    """
    if viewing is None or viewing.episode_id is not None or viewing.subject is None:
        return
    TvProgress.objects.live().filter(
        user=user,
        derived=False,
        state=TvProgress.WATCHED,
        activity__isnull=True,
        **{container_field(viewing.subject): viewing.subject},
    ).exclude(visibility=viewing.visibility).update(visibility=viewing.visibility)
    moved = (
        TvWatch.objects.filter(
            user=user,
            swept_by=viewing,
            session__isnull=True,
            rating__isnull=True,
            review="",
            activity__isnull=True,
        )
        .exclude(visibility=viewing.visibility)
        .update(visibility=viewing.visibility)
    )
    if moved:
        recompute_progress(user, viewing.subject)


def record_the_sweep(user, viewing, episodes) -> None:
    """Point every episode this viewing swept in back at the viewing that wrote it.

    Only bare ones: a graded, reviewed, run-ticked or noted episode was the member's own gesture.
    """
    episodes = list(episodes)
    if not episodes or viewing is None or viewing.episode_id is not None:
        return
    TvWatch.objects.filter(
        user=user,
        episode__in=episodes,
        session__isnull=True,
        swept_by__isnull=True,
        rating__isnull=True,
        review="",
        activity__isnull=True,
    ).update(swept_by=viewing)


def episodes_covered(viewing: TvWatch, picked=()) -> list[tuple[int, int]]:
    """The episodes a viewing of a season or a series covered, as season/number pairs.

    The swept ones plus the picker's ``picked``.
    """
    if viewing.pk is None or viewing.episode_id is not None:
        return []
    covered = Q(swept_by=viewing)
    picked = list(picked)
    if picked:
        covered |= Q(episode__in=picked)
    return list(
        TvWatch.objects.filter(covered, user=viewing.user)
        .order_by("episode__season__season_number", "episode__episode_number")
        .values_list("episode__season__season_number", "episode__episode_number")
        .distinct()
    )


def carry_the_sweep(user, viewing, was) -> list:
    """Settle what a viewing moved from the date ``was`` to the date it says carries along.

    Only swept episodes follow, or the viewing is dragged back; one with its own note is returned.
    """
    dated = {
        "watched_date": viewing.watched_date,
        "watched_precision": viewing.watched_precision,
        "watched_zone": viewing.watched_zone,
    }
    if was is None or was == tuple(dated.values()):
        return []
    if viewing.episode_id is not None:
        if viewing.swept_by_id is not None:
            TvWatch.objects.filter(pk=viewing.pk).update(swept_by=None)
            viewing.swept_by = None
        return []
    # Bare as it is, not as the sweep left it: a tick graded afterwards is the member's own day.
    swept = TvWatch.objects.filter(
        user=user, swept_by=viewing, rating__isnull=True, review=""
    ).exclude(**dated)
    rewritten = []
    for published in swept.filter(activity__isnull=False, activity__deleted_at__isnull=True):
        before = said(published)
        published.watched_date = viewing.watched_date
        published.watched_precision = viewing.watched_precision
        published.watched_zone = viewing.watched_zone
        published.save()
        rewritten.append((published, before))
    # What is left still needs moving: the ones saved above are on the new day.
    swept.update(**dated)
    return rewritten
