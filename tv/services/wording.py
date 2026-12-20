"""What a series entry's note says: its verb, episodes and standing, read by the publisher only."""

from __future__ import annotations

from django.utils import timezone
from django.utils.functional import Promise
from django.utils.text import format_lazy
from django.utils.translation import npgettext_lazy, pgettext_lazy

from fedi.models import FediActivity
from fedi.services.tv import (
    SHELF_STATE_TO_WIRE,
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
from ..selectors import progress_state, published_as, released_episodes_under
from .completion import finish_already_said
from .sweeps import episodes_covered


def watch_wire_state(watch):
    """What a viewing says on the wire: finished, given up on, or as far as they have got.

    An episode always travels as finished; a season or series as its standing says, whoever for.
    """
    subject = watch.subject
    if subject is None or isinstance(subject, TvEpisode):
        return WIRE_COMPLETE
    return SHELF_STATE_TO_WIRE.get(progress_state(watch.user, subject), WIRE_PROGRESS)


def is_watched(user, container, visibility=None) -> bool:
    """Whether the member's standing on this container says they have finished it.

    For a note addressed ``visibility``, only a standing everyone it reaches may read counts.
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

    Decided once at the first write (``finished_before``) and read back off the note after.
    """
    if viewing.episode_id or (viewing.rating is None and not viewing.review):
        return False
    if watch_wire_state(viewing) != WIRE_COMPLETE:
        return False
    # A note moving to another audience is written anew: the old audience's reading does not carry
    # over.
    said = viewing.activity.payload.get("object") if viewing.activity else None
    if isinstance(said, dict) and not moved:
        return bool(published_as(viewing))
    return finish_told_before(viewing, finished_before)


def finish_told_before(viewing, finished_before=None) -> bool:
    """Whether the finish of a viewing's subject had been told before this viewing was written.

    ``finished_before`` is what the gesture took before ticking anything, when it ticked something.
    """
    if finished_before is not None:
        return finished_before
    # Logged with no picker: nothing was ticked, so the standing is as before.
    return finish_already_said(viewing.user, viewing.subject, viewing.visibility)


def episodes_named(viewing, picked=None) -> list[dict]:
    """The stretches a viewing of a season or a series names, when it covered only part.

    ``picked`` is the picker's ticks, ``None`` when none; a re-save keeps the note's episodes.
    """
    if viewing.episode_id or watch_wire_state(viewing) == WIRE_COMPLETE:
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


def session_verb(level, spans, ticks, complete, *, again=False) -> Promise:
    """How a run opens its sentence: what it did, to which episodes, and ``again`` or not.

    Lazy, so the note spells it in its own language; stretches tell evenings on one season apart.
    """
    if level == "episode":
        return watched_verb(again=again)
    if complete:
        return pgettext_lazy("note sentence", "Finished")
    said = _episodes_said(spans)
    if said:
        # No "episodes" before it: the notation says so, and the link names the season.
        if again:
            return format_lazy(
                pgettext_lazy("note sentence", "Rewatched {episodes} of"), episodes=said
            )
        return format_lazy(pgettext_lazy("note sentence", "Watched {episodes} of"), episodes=said)
    if again:
        many = npgettext_lazy(
            "note sentence", "Rewatched {count} episode of", "Rewatched {count} episodes of", ticks
        )
    else:
        many = npgettext_lazy(
            "note sentence", "Watched {count} episode of", "Watched {count} episodes of", ticks
        )
    return format_lazy(many, count=ticks)


def watched_verb(*, again=False) -> Promise:
    if again:
        return pgettext_lazy("note sentence", "Rewatched")
    return pgettext_lazy("note sentence", "Watched")


def _episodes_said(spans) -> str:
    """The stretches a run covered, in the notation every surface writes them in.

    "S03E06–E07" is untranslated, the same in every language.
    """
    if not spans or len(spans) > SPELLED_OUT_SPANS:
        return ""
    return ", ".join(
        label["first"] if label["shape"] == "one" else f"{label['first']}–{label['last']}"
        for label in episode_labels(spans)
    )


def watching_said_before(note, user, container, level):
    """The "Watching" ``user`` published about ``container`` in the correction window.

    Read off the notes, not the standing: a finishing viewing has moved the standing on by then.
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
