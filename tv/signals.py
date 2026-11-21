"""Restating the notes evenings published before they said which episodes they covered.

Nothing here is a signal any more: the name is kept because migrations ``tv.0017``
and ``tv.0018`` import :func:`restate_watch_session` from this module, and a
migration already applied is never edited.
"""

from __future__ import annotations

from fedi.services.entry_notes import may_deliver
from fedi.services.tv import WATCH_STATE_FIELD, WIRE_COMPLETE, WIRE_PROGRESS, episode_spans
from moviebuff.viewing_dates import Precision

from .selectors import session_episodes
from .services.notes import publish_tv_note
from .services.wording import session_verb


def restate_watch_session(session) -> bool:
    """Rewrite what a run's published note says, without changing what it said.

    Every evening published before a note carried which episodes it covered says
    the one thing a shelf state can say — that a season is under way — and so
    does every other evening spent on that season. This restates them: the
    stretches into the sentence and into the field beside it, and the ``Update``
    that carries the correction to every server holding the post.

    What the note *said* is read back off the note rather than counted afresh: a
    season finished weeks after the evening must not turn that evening's post
    into "Finished". Only the wording and the fields beside it change.

    An evening of one episode is restated too. Its sentence does not move — the
    link names the episode — but the note gains where the season it belongs to
    stands, which is what a card puts its badge beside.

    Returns whether anything was restated, so a backfill can say what it did.
    """
    activity = session.activity
    if activity is None:
        return False
    subject, level = session.subject, session.level
    if subject is None or level is None:
        return False
    episodes = session_episodes(session)
    if not episodes:
        return False
    spans = episode_spans(episodes)
    said = activity.payload.get("object", {}).get(WATCH_STATE_FIELD) or WIRE_PROGRESS
    publish_tv_note(
        session,
        wire_state=said,
        verb=session_verb(level, spans, len(episodes), said == WIRE_COMPLETE),
        watched_date=session.last_tick_at,
        watched_precision=Precision.DAY,
        delivered=may_deliver(session.user, "fedi_rating_review"),
        watched=spans,
    )
    return True
