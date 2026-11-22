"""Restating the notes evenings published before they said which episodes they covered.

Not a signal: migrations ``tv.0017`` and ``tv.0018`` import :func:`restate_watch_session` from here.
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

    Returns whether anything was restated; the ``Update`` carries the stretches to every server.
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
        delivered=may_deliver(session.user),
        watched=spans,
    )
    return True
