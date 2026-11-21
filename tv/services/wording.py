"""What a series entry's note says: its verb, its episodes, where the series stands.

Read off the member's entries as they are once a write is done, by the publisher
(:mod:`tv.services.publishing`) and nowhere else. The note it is said in is built
in :mod:`fedi`.
"""

from __future__ import annotations

from django.utils import timezone

from fedi.models import FediActivity
from fedi.services.tv import (
    SPELLED_OUT_SPANS,
    WATCH_STATE_FIELD,
    WATCHED_EPISODES_FIELD,
    WIRE_COMPLETE,
    WIRE_PROGRESS,
    episode_labels,
    episode_spans,
)
from fedi.utils import absolute_url
from moviebuff.shelf_rows import CORRECTION_WINDOW
from moviebuff.visibility import sayable_in

from ..models import TvEpisode, TvProgress, TvSeason, TvWatch, TvWatchSession
from ..selectors import published_as, released_episodes_under
from .completion import finish_already_said
from .sweeps import episodes_covered


def watch_wire_state(watch):
    """What a viewing says on the wire: finished, or as far as they have got.

    An episode is atomic — seen or not — so it always travels as finished. A
    season or a series travels as whatever the count underneath it says, so that
    marking a run still coming out reads to a peer the way it reads here: up to
    date, not over. The standing is written before the viewing for this reason,
    and read whoever it is for: a season marked watched is the member saying so
    themselves, to whoever they chose.
    """
    subject = watch.subject
    if subject is None or isinstance(subject, TvEpisode):
        return WIRE_COMPLETE
    return WIRE_COMPLETE if is_watched(watch.user, subject) else WIRE_PROGRESS


def is_watched(user, container, visibility=None) -> bool:
    """Whether the member's standing on this container says they have finished it.

    Asked for a note addressed ``visibility``, only a standing everyone it
    reaches may read counts: an evening in public must not tell that a season
    was finished when one of its episodes was kept to its author.
    """
    field = "season" if isinstance(container, TvSeason) else "show"
    standings = TvProgress.objects.live().filter(
        user=user, state=TvProgress.WATCHED, **{field: container}
    )
    if visibility is not None:
        standings = standings.filter(visibility__in=sayable_in(visibility))
    return standings.exists()


def said_afterwards(viewing, *, moved=False, finished_before=None) -> bool:
    """Whether a viewing of a season or a series grades or reviews it after the fact.

    A season finished one episode at a time already said "Finished" in the
    evening that ended it; a grade or words given to it afterwards are a rating
    or a review of it, and saying "finished" again posted the same season twice.
    Decided once, when its note is first written — by whether the standing was
    already "watched" before this viewing (``finished_before``) — and
    read back off that note at every later rewrite, so that correcting a date
    does not turn a review into a second finish, or a finish into a review.
    Nothing graded and nothing written is no rating and no review, and a season
    no longer seen whole is not finished: either way the viewing speaks as one.
    """
    if viewing.episode_id or (viewing.rating is None and not viewing.review):
        return False
    if watch_wire_state(viewing) != WIRE_COMPLETE:
        return False
    # A note moving to another audience is written anew for it, and what was told
    # to the old one is not what the new one has read.
    said = viewing.activity.payload.get("object") if viewing.activity else None
    if isinstance(said, dict) and not moved:
        return bool(published_as(viewing))
    return finish_told_before(viewing, finished_before)


def finish_told_before(viewing, finished_before=None) -> bool:
    """Whether the finish of a viewing's subject had been told before this viewing was written.

    ``finished_before`` is the answer the gesture that wrote the viewing took before
    ticking anything, when it ticked something.
    """
    if finished_before is not None:
        return finished_before
    # Logged with no picker: nothing was ticked, so now is as it was before.
    return finish_already_said(viewing.user, viewing.subject, viewing.visibility)


def episodes_named(viewing, picked=None) -> list[dict]:
    """The stretches a viewing of a season or a series names, when it covered only part.

    "Watched Season 3" over two of its twelve episodes would claim it finished,
    so a viewing that leaves the subject under way says which episodes it was, as
    an evening of them does. One that covered every episode out says the subject:
    a rewatch under way is not two episodes of it. A viewing saved again with no
    picker behind it, an edit of its grade or its date, keeps the episodes its
    note already named. ``picked`` are the episodes ticked in the picker it was
    saved from, ``None`` when there was none.
    """
    if viewing.episode_id or watch_wire_state(viewing) != WIRE_PROGRESS:
        return []
    covered = episodes_covered(viewing, picked or ())
    if not covered and picked is None:
        return spans_said(viewing)
    if not covered or len(covered) >= len(released_episodes_under(viewing.subject)):
        return []
    return episode_spans(covered)


def spans_said(row) -> list:
    """The episodes the note ``row`` published last named, as it named them."""
    if row.activity is None:
        return []
    identity = row.activity.payload.get("object", {}).get("tv") or {}
    return identity.get(WATCHED_EPISODES_FIELD, [])


def session_verb(level, spans, ticks, complete) -> str:
    """How a run opens its sentence: what it did, and to which episodes.

    An episode is atomic and simply watched. A season or a series is either
    finished or as far in as the evening got — which used to be a bare count, so
    three evenings on one season published three sentences a reader could not
    tell apart. The stretches are what tell them apart, and they are said here in
    the same shape a card says them in: see
    :func:`~fedi.services.tv.episode_labels`.
    """

    if level == "episode":
        return "Watched"
    if complete:
        return "Finished"
    said = _episodes_said(spans)
    if said:
        # No "episodes" before it: the notation says so, and the link that
        # follows names the season it belongs to.
        return f"Watched {said} of"
    return f"Watched {ticks} episode{'s' if ticks != 1 else ''} of"


def _episodes_said(spans) -> str:
    """The stretches a run covered, in the notation every surface writes them in.

    Not translated and not spelled out: "S03E06–E07" is the same in every
    language the site speaks, and it is what a card says a line above the same
    numbers. See :func:`~fedi.services.tv.episode_labels`.
    """
    if not spans or len(spans) > SPELLED_OUT_SPANS:
        return ""
    return ", ".join(
        label["first"] if label["shape"] == "one" else f"{label['first']}–{label['last']}"
        for label in episode_labels(spans)
    )


def watching_said_before(note, user, container, level):
    """The "Watching" ``user`` published about ``container`` inside the correction window,
    before ``note``.

    Read off the notes themselves rather than off the standing: a viewing that
    finishes the season has moved the standing on, and let go of its note, by the
    time its own note is written. A standing's note is the one no viewing and no
    evening carries.
    """
    carried = [
        *TvWatch.all_viewings.filter(user=user, activity__isnull=False).values_list(
            "activity", flat=True
        ),
        *TvWatchSession.objects.filter(user=user, activity__isnull=False).values_list(
            "activity", flat=True
        ),
    ]
    return (
        FediActivity.objects.filter(
            actor=note.actor,
            type__in=("Create", "Update"),
            deleted_at__isnull=True,
            created_at__gte=timezone.now() - CORRECTION_WINDOW,
            created_at__lt=note.created_at,
            **{
                f"payload__object__{WATCH_STATE_FIELD}": WIRE_PROGRESS,
                "payload__object__tv__type": level,
                "payload__object__tag__0__href": absolute_url(container.get_absolute_url()),
            },
        )
        .exclude(pk__in=carried)
        .order_by("-created_at")
        .first()
    )
