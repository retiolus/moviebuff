"""Writing a list's first post as a record of the past rather than as news.

A list that existed before lists federated is a real thing a peer reading the
account should find, but none of it is news, and announcing every such list at
once would flood every follower's feed. An activity written inside
:func:`backfilling` is marked, and being marked it is:

- delivered to nobody, now or later;
- kept out of the timelines, which are what people read for what is happening;
- served all the same on the member's own page and in their outbox, which are
  what people read for what somebody has watched.

A member's entries do not come through here: whoever writes one says whether it
is news when its note is first written (:mod:`fedi.services.entry_notes`).
"""

from __future__ import annotations

import threading
from contextlib import contextmanager

_state = threading.local()


def is_backfilling() -> bool:
    """Whether the work being done right now is a backfill."""
    return getattr(_state, "depth", 0) > 0


@contextmanager
def backfilling():
    """Mark everything written in this block as a record, not an announcement.

    Nested rather than boolean, so an import that calls something which is
    itself a backfill does not come out of the inner one announcing again.
    """
    _state.depth = getattr(_state, "depth", 0) + 1
    try:
        yield
    finally:
        _state.depth -= 1
