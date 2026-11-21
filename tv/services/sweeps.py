from __future__ import annotations

from django.contrib.auth.base_user import AbstractBaseUser
from django.db.models import Q

from ..models import TvProgress, TvWatch, container_field
from .notes import said
from .progress import recompute_progress, recount_around_what_was_typed


def restamp_the_sweep(
    user: AbstractBaseUser, viewing: TvWatch | None, *, fill_only: bool = False
) -> None:
    """Give what a viewing swept in the viewing's own visibility, and recount.

    A season set to "only me" after the fact takes its episodes with it — the bare
    ticks it wrote, and the "watched" it declared over them, which rides with the
    viewing and has no note of its own — and the standing counted from them
    follows. An episode that published a note of its own keeps its audience: it
    can only change it with a ``Delete``, and nobody asked it to.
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
    if moved and fill_only:
        recount_around_what_was_typed(user, viewing.subject)
    elif moved:
        recompute_progress(user, viewing.subject)


def record_the_sweep(user, viewing, episodes) -> None:
    """Point every episode this viewing swept in back at the viewing that wrote it.

    What lets a history draw one line for a season marked whole rather than
    eleven. Only the bare ones: a viewing somebody graded or reviewed, one already
    ticked off in a run of its own, or one that published a note of its own, was a
    gesture of theirs and answers to nobody. Updated through the queryset: a
    hundred episodes are one statement, and none of them says anything new.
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

    Those it swept in, and those the member ticked in its picker as it was saved
    (``picked``) — an episode already ticked in an evening of its own is
    claimed by nobody's sweep, and is still one this viewing says was seen.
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
    """Settle what a viewing moved from the date ``was`` to the date it says now carries along.

    ``was`` is the date and its precision the viewing held before, ``None`` for
    a viewing just written.

    A member correcting the day they finished a season is correcting one claim,
    not twenty-four. The episodes underneath were never dated by them: they were
    swept in by this viewing and have only ever carried its word, so they follow it
    when it moves.

    Left behind, they also undid the correction on the spot.
    :func:`~tv.services.completion.carry_completion_up` reads the latest of them
    and drags the viewing up to it, so a member setting an earlier day watched the
    old one come straight back, in the same request, with nothing said about it.

    Only the swept ones move. An episode ticked off on its own, or one somebody
    graded or reviewed, was a gesture of theirs and dates itself — and those are
    exactly the ones that must still be able to carry a finished season forward,
    which is the case this function has to leave alone. So is an episode whose
    day the member set themselves: moving the viewing of one episode takes it out
    of the sweep that dated it, and nothing drags it along afterwards.

    A swept episode given an audience of its own published a note, and that note
    says the day too: one still standing is returned, with what it said before,
    for its note to be rewritten with the day rather than left on the old one. One
    the member took down is moved without a word — rewriting it would publish it
    again.
    """
    dated = {"watched_date": viewing.watched_date, "watched_precision": viewing.watched_precision}
    if was is None or was == tuple(dated.values()):
        return []
    if viewing.episode_id is not None:
        if viewing.swept_by_id is not None:
            TvWatch.objects.filter(pk=viewing.pk).update(swept_by=None)
            viewing.swept_by = None
        return []
    # Bare as it is now, not as it was when the sweep ran: a tick swept in blank
    # and graded afterwards keeps its link to the viewing, and moving it would take
    # a day away from somebody who had since made that episode their own.
    swept = TvWatch.objects.filter(
        user=user, swept_by=viewing, rating__isnull=True, review=""
    ).exclude(**dated)
    rewritten = []
    for published in swept.filter(activity__isnull=False, activity__deleted_at__isnull=True):
        before = said(published)
        published.watched_date = viewing.watched_date
        published.watched_precision = viewing.watched_precision
        published.save()
        rewritten.append((published, before))
    # What is left still needs moving: the ones saved above are on the new day.
    swept.update(**dated)
    return rewritten
