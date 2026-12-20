"""Where a member stands, counted from the episodes underneath."""

from __future__ import annotations

from functools import reduce

from django.db.models import Count
from django.utils import timezone

from fedi.audience import Visibility, narrower, widest
from moviebuff.shelf_rows import retract
from moviebuff.viewings import SOURCE_MANUAL
from moviebuff.visibility import default_for

from ..models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, container_field
from ..selectors import progress_includes_specials
from .notes import standing_moved, standing_taken_back


def set_progress(user, subject, state, *, visibility=None, source=SOURCE_MANUAL, sent=True):
    """Set ``user``'s standing on a show or a season by hand.

    ``sent``: whether the standing is news to followers; an import's is not.
    """
    field = container_field(subject)
    entry = TvProgress.objects.live().filter(user=user, **{field: subject}).first()
    if entry is None:
        entry = TvProgress(user=user, **{field: subject})
    was = entry.state if entry.pk is not None else None
    if entry.pk is None or entry.derived:
        # A count was only as visible as its ticks; the member's word takes what they chose, or
        # their default.
        entry.visibility = visibility or default_for(user)
    entry.state = state
    entry.derived = False
    entry.source = source
    entry.save()
    standing_moved(entry, was=was, sent=sent)
    return entry


def given_up_on(subject):
    """What giving up on ``subject`` gives up on: only ever a whole series."""
    return subject.show if isinstance(subject, TvSeason) else subject


def clear_progress(user, subject, *, forget=False):
    """Take back the standing ``user`` typed, leaving what their ticks still say.

    The count is asked again afterwards: the episodes ticked underneath are still ticked.
    """
    field = container_field(subject)
    for entry in TvProgress.objects.live().filter(user=user, **{field: subject}):
        # A counted standing is nobody's gesture: no history to leave, it simply goes.
        destroyed = retract(entry, forget=forget or entry.derived)
        standing_taken_back(entry, destroyed=destroyed)
    recompute_progress(user, subject)


def recompute_progress(user, subject) -> None:
    """Work the standing out again for every container ``subject`` sits in.

    The roll-up, stored after each write that moves an episode; runs upwards only.
    """
    for container in _containers_of(subject):
        _store_derived_progress(user, container)


def _containers_of(subject):
    """Return the containers a subject's standing is a fact about, innermost first.

    A series answers for its seasons too, or unmarking it leaves them "watched".
    """
    if isinstance(subject, TvEpisode):
        return [subject.season, subject.season.show]
    if isinstance(subject, TvSeason):
        return [subject, subject.show]
    if isinstance(subject, TvShow):
        return [*TvSeason.objects.filter(show=subject), subject]
    return []


def take_back_giving_up(user, subject, *, dated) -> None:
    """Clear a hand-set "dropped" above a subject somebody watched after giving up on it.

    Only after: catching up on what was seen before giving up leaves it. Adding side only.
    """
    if dated is None:
        return
    for container in _containers_of(subject):
        for entry in TvProgress.objects.live().filter(
            user=user,
            derived=False,
            state=TvProgress.DROPPED,
            updated_at__lt=dated,
            **{container_field(container): container},
        ):
            # The one link to the post that said it.
            entry.removed_at = timezone.now()
            entry.save(update_fields=["removed_at"])


def _store_derived_progress(user, container) -> None:
    """Write what the episodes say about ``container``, or take back what they said."""
    state = _counted_state(user, container)
    field = container_field(container)
    entry = TvProgress.objects.live().filter(user=user, **{field: container}).first()
    if state is None:
        # Nothing ticked: a counted standing goes; a typed one is only the member's to take back.
        if entry is not None and entry.derived:
            entry.delete()
        return
    visibility = _seen_visibility(user, container, state)
    if entry is not None and entry.state == state:
        # Already right: left untouched so a declared series stays the member's word, not a count.
        # A count is still as visible as its ticks, which may have moved.
        if entry.derived and entry.visibility != visibility:
            entry.visibility = visibility
            entry.save(update_fields=["visibility", "updated_at"])
        return
    if entry is not None and not entry.derived and not _may_replace(entry.state, state):
        return
    if entry is None:
        entry = TvProgress(user=user, **{field: container})
    was = entry.state if entry.pk is not None else None
    entry.state = state
    entry.derived = True
    entry.visibility = visibility
    entry.save()
    standing_moved(entry, was=was, sent=False)


def _may_replace(said, counted) -> bool:
    """Whether a counted standing may take the place of one the member typed.

    A count never lowers a declaration: only :func:`take_back_giving_up` contradicts a word.
    """
    return not (
        said == TvProgress.WATCHED and counted == TvProgress.WATCHING or said == TvProgress.DROPPED
    )


def is_finished(user, container) -> bool:
    """Whether every episode ``container`` announces has been seen, with none still to come.

    The one reckoning of "finished", also the day a season or series is dated finished.
    """
    return _counted_state(user, container) == TvProgress.WATCHED


def _counted_state(user, container):
    """Return what the episodes under ``container`` say, or ``None`` if they say nothing.

    ``watched`` only once every *announced* episode is seen: a season still airing is not finished.
    """
    seen, announced = _seen_and_announced(user, container)
    if not seen:
        return None
    if announced and seen >= announced and not _more_to_come(user, container):
        return TvProgress.WATCHED
    return TvProgress.WATCHING


def seasons_counted(user, container):
    """Return the seasons whose episodes say where ``user`` stands on ``container``."""
    if isinstance(container, TvSeason):
        return TvSeason.objects.filter(pk=container.pk)
    seasons = TvSeason.objects.filter(show=container)
    if not progress_includes_specials(user):
        # Specials the member counts out must not keep a series from finishing.
        seasons = seasons.exclude(season_number=0)
    return seasons


def _seen_visibility(user, container, state) -> str:
    """Return who may read a standing counted from the viewings under ``container``.

    Under way is as visible as the widest tick; finished as the narrowest episode.
    """
    per_episode: dict[int, list[str]] = {}
    for episode_id, visibility in TvWatch.objects.filter(
        user=user, episode__season__in=seasons_counted(user, container)
    ).values_list("episode_id", "visibility"):
        per_episode.setdefault(episode_id, []).append(visibility)
    each = [widest(seen) for seen in per_episode.values()]
    if state != TvProgress.WATCHED:
        return widest(each)
    return reduce(narrower, each, Visibility.PUBLIC) if each else Visibility.DIRECT


def _seen_and_announced(user, container):
    """Count the episodes ticked under a container, against the number it holds."""
    seasons = seasons_counted(user, container)
    seen = (
        TvWatch.objects.filter(user=user, episode__season__in=seasons)
        .values("episode")
        .distinct()
        .count()
    )
    announced = sum(
        max(row["episode_count"], row["ingested"])
        for row in seasons.annotate(ingested=Count("episodes")).values("episode_count", "ingested")
    )
    return seen, announced


def _more_to_come(user, container) -> bool:
    """Whether the catalogue says another episode of this container is still due.

    A season is answered by its own episodes; a show by what TMDB dates next. One ``user`` saw
    ahead of its airing is not due, once TMDB says how many episodes its season holds.
    """
    today = timezone.localdate()
    seen_ahead = TvWatch.objects.filter(
        user=user, episode__air_date__gt=today, episode__season__episode_count__gt=0
    )
    ahead = TvEpisode.objects.filter(air_date__gt=today).exclude(
        pk__in=seen_ahead.values("episode")
    )
    if isinstance(container, TvSeason):
        return ahead.filter(season=container).exists()
    # Compared with today: a passed date is not due. Episodes are read too: an opened season can
    # hold one dated ahead.
    next_one = container.next_air_date
    return (
        next_one is not None
        and next_one > today
        and not seen_ahead.filter(
            episode__season__show=container, episode__air_date=next_one
        ).exists()
    ) or ahead.filter(season__show=container).exists()


def already_tracked(user, subject, **only) -> bool:
    """Whether the member already holds a standing on this subject, typed or counted."""
    return (
        TvProgress.objects.live()
        .filter(user=user, **{container_field(subject): subject}, **only)
        .exists()
    )
