"""The one note a run of episodes carries, and the "Watching" a newer note overtakes."""

from __future__ import annotations

from fedi.services.entry_notes import may_deliver
from fedi.services.notes import forget_note, withdraw_note
from fedi.services.tv import WIRE_COMPLETE, WIRE_PROGRESS, episode_spans
from fedi.services.tv_notes import filed_under
from moviebuff.viewing_dates import Precision, is_news
from moviebuff.visibility import sayable_in

from ..models import TvProgress
from ..selectors import session_episodes
from .notes import publish_tv_note
from .wording import is_watched, session_verb, watching_said_before


def taken_down(session) -> bool:
    """Whether the member took a run's note down: then the run has nothing more to say."""
    return session.activity is not None and session.activity.deleted_at is not None


def publish_run(session, *, sent: bool | None = None, rewrite_only: bool = False) -> None:
    """Raise or rewrite the one note a run of episodes carries, as it stands now.

    Every settle rewrites the same note, with no "has anything changed" guard.
    """
    if taken_down(session) or (rewrite_only and session.activity is None):
        # Taken down by its author: a later tick is no reason to publish it again.
        return
    subject, level = session.subject, session.level
    if subject is None:
        return
    episodes = session_episodes(session)
    if not episodes:
        return
    # Which episodes, not how many: three evenings on one season say different things about the
    # evening.
    spans = episode_spans(episodes)
    complete = level == "episode" or is_watched(session.user, subject, session.visibility)
    published = may_deliver(session.user)
    if sent is None:
        sent = is_news(session.last_tick_at, Precision.DAY)
    note = publish_tv_note(
        session,
        wire_state=WIRE_COMPLETE if complete else WIRE_PROGRESS,
        verb=session_verb(level, spans, len(episodes), complete),
        watched_date=session.last_tick_at,
        watched_precision=Precision.DAY,
        delivered=published,
        sent=sent,
        watched=spans,
    )
    unsay_watching_said_just_now(session, note, published=published)


def unsay_watching_said_just_now(entry, note, *, published) -> None:
    """Withdraw the "Watching" a viewing has just overtaken, said moments before it.

    Only in the correction window, for a viewing news to the same readers and newer than it.
    """
    if note is None or note.backfilled:
        return
    if not (published or not may_deliver(entry.user)):
        return
    container, level = filed_under(entry.subject, entry.level)
    said = watching_said_before(note, entry.user, container, level)
    if said is None or note.visibility not in sayable_in(said.visibility):
        return
    withdraw_note(entry.user, said, said.payload["object"]["id"])
    for standing in TvProgress.objects.filter(user=entry.user, activity=said):
        forget_note(standing)
