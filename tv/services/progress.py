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
    """Set ``user``'s standing on a show or a season by hand — the fact axis.

    What a member types, as opposed to what :func:`recompute_progress` counts.
    It is recorded as theirs, so unticking the last episode under it later does
    not sweep away a sentence nobody derived. An episode has no standing: it is
    seen or it is not, and the viewing says so. ``sent`` is whether the standing
    is news to the member's followers; an import's is not.
    """
    field = container_field(subject)
    entry = TvProgress.objects.live().filter(user=user, **{field: subject}).first()
    if entry is None:
        entry = TvProgress(user=user, **{field: subject})
    was = entry.state if entry.pk is not None else None
    if entry.pk is None or entry.derived:
        # A count was only as visible as the ticks under it. The member's own
        # word is theirs to address: what they chose, or their default.
        entry.visibility = visibility or default_for(user)
    entry.state = state
    entry.derived = False
    entry.source = source
    entry.save()
    standing_moved(entry, was=was, sent=sent)
    return entry


def clear_progress(user, subject, *, forget=False):
    """Take back the standing ``user`` typed, leaving what their ticks still say.

    Clearing takes down the sentence and the note that published it, and then the
    count is asked again — because the episodes ticked underneath are still ticked,
    and a card that answered "not started" over a bar reading two of four was
    contradicting itself in the space of one line. That is what ``derived`` is for:
    what is left after a member unsays their own words is whatever their viewings
    say without them.
    """
    field = container_field(subject)
    for entry in TvProgress.objects.live().filter(user=user, **{field: subject}):
        # A counted standing is nobody's gesture — the viewings underneath are the
        # statement — so it has no history to leave behind and simply goes.
        destroyed = retract(entry, forget=forget or entry.derived)
        standing_taken_back(entry, destroyed=destroyed)
    recompute_progress(user, subject)


def recompute_progress(user, subject) -> None:
    """Work the standing out again for every container ``subject`` sits in.

    The roll-up. Ticking an episode is a fact about its season and about its
    series too, and reading that back by counting episodes on every shelf page
    would cost a query per series; so it is counted once, here, after each write
    that moves an episode, and stored.

    It runs upwards only. A season is answered by its own episodes and a show by
    its seasons', so there is nothing below an episode to ask and nothing above a
    show to tell — the carry *down* is a separate thing, done by whoever ticks the
    episodes (:func:`~tv.services.viewings.set_watched`,
    :func:`~tv.services.viewings.quick_watch`).
    """
    for container in _containers_of(subject):
        _store_derived_progress(user, container)


def _containers_of(subject):
    """Return the containers a subject's standing is a fact about, innermost first.

    A series answers for its seasons as well as for itself. Asked about a show
    alone, this used to return the show alone — so unmarking a series left every
    one of its seasons standing on "watched" with nothing ticked underneath, and
    the series came straight back onto the shelf it had just been taken off,
    because a shelf reads a season's standing as its series'.
    """
    if isinstance(subject, TvEpisode):
        return [subject.season, subject.season.show]
    if isinstance(subject, TvSeason):
        return [subject, subject.show]
    if isinstance(subject, TvShow):
        return [*TvSeason.objects.filter(show=subject), subject]
    return []


def recount_around_what_was_typed(user, subject) -> None:
    """Recount for a write that only fills in, leaving every standing the member typed.

    A count is not them saying so: it has just been overtaken by these ticks, and two
    rows of one import landing on one season would otherwise stop at what the first
    ticked. Per container, because a recount writes all of them, and a recount may
    otherwise raise a typed "watching" (see :func:`_may_replace`).
    """
    for container in _containers_of(subject):
        if not already_tracked(user, container, derived=False):
            _store_derived_progress(user, container)


def take_back_giving_up(user, subject, *, dated) -> None:
    """Clear a hand-set "dropped" above a subject somebody watched after giving up on it.

    Watching an episode of a series after marking it dropped says plainly enough
    that it was not dropped after all. Only after: catching up on what one saw
    before giving up is filling in the past, and leaves the decision standing; a
    viewing with no date says nothing about when, and leaves it too. The same on
    every path a viewing arrives by. Said on the *adding* side on purpose: a
    recount runs when a viewing is removed too, and doing it there put a series
    back on "watching" the moment somebody tidied up a single tick under one they
    had deliberately given up on. The "Dropped" post stays where it was published:
    it was true when it was said, and it is how the series went.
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
            # Kept, marked, as the one link to the post that said it.
            entry.removed_at = timezone.now()
            entry.save(update_fields=["removed_at"])


def _store_derived_progress(user, container) -> None:
    """Write what the episodes say about ``container``, or take back what they said."""
    state = _counted_state(user, container)
    field = container_field(container)
    entry = TvProgress.objects.live().filter(user=user, **{field: container}).first()
    if state is None:
        # Nothing under it is ticked any more. A standing a count put there has
        # nothing left to stand on and goes; one the member typed is a sentence
        # only they may take back, so it stays exactly where they left it.
        if entry is not None and entry.derived:
            entry.delete()
        return
    visibility = _seen_visibility(user, container, state)
    if entry is not None and entry.state == state:
        # Already saying the right thing. Left untouched rather than rewritten,
        # so a member who declared a series watched keeps the declaration as
        # theirs even when the count agrees with it — and unticking an episode
        # later takes back a count, never their word. A count is still as
        # visible as the ticks it rests on, which may have moved.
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

    A count never lowers a declaration. Somebody who marked a series watched from
    a list that named no episodes has said they finished it; ticking one episode
    afterwards — a rewatch, a gap filled in — records one more episode seen, and
    is no reason to tell them they are one in and counting.

    It may only raise one. Contradicting a member's word is the business of the
    write that contradicts it — see :func:`take_back_giving_up`, which runs when
    an episode is *added* — and never of a recount, because a recount also runs
    when one is taken away. It ran there too, so deleting a single viewing under a
    series somebody had given up on put it back on "watching", while every peer
    went on reading that they had dropped it.
    """
    return not (
        said == TvProgress.WATCHED and counted == TvProgress.WATCHING or said == TvProgress.DROPPED
    )


def is_finished(user, container) -> bool:
    """Whether every episode ``container`` announces has been seen, with none still to come.

    The one reckoning of "finished": the standing reads it, and so does the day a
    season or a series is dated as finished on.
    """
    return _counted_state(user, container) == TvProgress.WATCHED


def _counted_state(user, container):
    """Return what the episodes under ``container`` say, or ``None`` if they say nothing.

    ``watched`` only once every episode the catalogue *announces* has been seen —
    not merely every episode aired so far. A season still coming out cannot be
    finished, however up to date a member is, and a series with another episode
    dated ahead of it cannot either. Being caught up is
    :func:`~tv.selectors.new_episodes_for`'s business, and it says so without
    claiming the thing is over.
    """
    seen, announced = _seen_and_announced(user, container)
    if not seen:
        return None
    if announced and seen >= announced and not _more_to_come(container):
        return TvProgress.WATCHED
    return TvProgress.WATCHING


def seasons_counted(user, container):
    """Return the seasons whose episodes say where ``user`` stands on ``container``."""
    if isinstance(container, TvSeason):
        return TvSeason.objects.filter(pk=container.pk)
    seasons = TvSeason.objects.filter(show=container)
    if not progress_includes_specials(user):
        # A member who counts the specials out of a series is not left short
        # of finishing it because one aired.
        seasons = seasons.exclude(season_number=0)
    return seasons


def _seen_visibility(user, container, state) -> str:
    """Return who may read a standing counted from the viewings under ``container``.

    A count says no more than the ticks do, and no less. Anybody who may read one
    of them can work out that the series is under way; only somebody who may read
    every episode can work out that it is finished. So under way is as visible as
    the widest tick, and finished as the narrowest episode — each episode as
    visible as the widest of its own ticks.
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


def _more_to_come(container) -> bool:
    """Whether the catalogue says another episode of this container is still due.

    A season is answered by its own episodes. It used to be answered by the
    series', on the reasoning that a run cannot be over while the show it belongs
    to has another episode dated ahead — but that is the show's business, not the
    season's, and it meant a season entirely aired and entirely seen could never
    read as finished for any series that was coming back. Which is most of them.

    A show is answered by what TMDB dates next for it, because a season it has not
    opened yet holds no episodes to count.
    """
    today = timezone.localdate()
    if isinstance(container, TvSeason):
        return container.episodes.filter(air_date__gt=today).exists()
    # Compared with today, not merely present: a date that has passed is not
    # something still due, and a stale one would otherwise hold a finished series
    # on "watching" until some page view happened to refresh it. The episodes are
    # read too, because a season already opened can hold one dated ahead that the
    # show's own field says nothing about.
    return (container.next_air_date is not None and container.next_air_date > today) or (
        TvEpisode.objects.filter(season__show=container, air_date__gt=today).exists()
    )


def already_tracked(user, subject, **only) -> bool:
    """Whether the member already holds a standing on this subject, typed or counted."""
    return (
        TvProgress.objects.live()
        .filter(user=user, **{container_field(subject): subject}, **only)
        .exists()
    )
