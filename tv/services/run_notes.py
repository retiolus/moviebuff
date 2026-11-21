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

    Every settle rewrites the same note — the same address, the same thread,
    whatever it has collected — until the window closes and the next tick opens a
    run of its own. There is no "has anything changed" guard: every caller is a
    deliberate moment — a tick added, taken back, or leaving the run — so settling
    is reason enough to speak. ``sent`` is whether the evening is news, when it has
    no note yet; left out, its last tick's day decides.
    """
    if taken_down(session) or (rewrite_only and session.activity is None):
        # Taken down by its author, it says nothing more: a later tick, or one
        # leaving, is no reason to publish it again.
        return
    subject, level = session.subject, session.level
    if subject is None:
        return
    episodes = session_episodes(session)
    if not episodes:
        return
    # Which episodes, not merely how many: three evenings on one season say the
    # same thing about the season and different things about the evening.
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

    Putting a season on "Watching" and then logging what was seen of it is one
    gesture in two presses, and must not reach followers as two posts about the
    same season a few seconds apart. Inside the correction window the standing's
    note was a step on the way, and the viewing, which says more, takes its place —
    provided the viewing is news to the same readers: a record of the past reaches
    nobody's feed, and a narrower audience leaves some readers watching the post go
    with nothing in its stead. Only a note newer than the "Watching" overtakes it,
    so correcting an old viewing never takes down what was said since. The
    standing itself stays where the member put it; only its note goes.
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
