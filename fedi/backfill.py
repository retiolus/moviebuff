"""Writing a member's past without announcing it as news.

An import brings years of viewings in at once. Each one is a real entry and has
to become a real note — a peer reading the account tomorrow should find that
history there, as it would find anything else — but none of it is news. Sending
a thousand Creates to every follower would put a decade into their feed in one
second, and no amount of it being true would make that anything but flooding.

So the notes are made and never announced. An activity written inside
:func:`backfilling` is marked, and being marked it is:

- delivered to nobody, now or later;
- kept out of the timelines, which are what people read for what is happening;
- served all the same on the member's own page and in their outbox, which are
  what people read for what somebody has watched.

That distinction — between a record and an announcement — is the whole of this
module. It is deliberately ambient rather than a parameter: the notes are built
by signals several layers below whatever asked for the write, and threading a
flag through every one of them would mean every future signal author remembering
to. The flag lives on the thread, and Celery gives each task its own.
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
