"""Putting a title on a member's watchlist and taking it off, for a film and a series alike.

The two watchlists — :class:`movies.models.Watchlist` and
:class:`tv.models.TvWatchlist` — answer the same gesture the same way, so it is
written once here; each app only says which table and which title.
"""

from django.db import IntegrityError, transaction

from moviebuff.shelf_rows import retract
from moviebuff.viewings import SOURCE_MANUAL
from moviebuff.visibility import default_for


def shelve(model, user, *, source=SOURCE_MANUAL, **title):
    """Put ``title`` on ``user``'s watchlist, unless it is there already.

    Returns the live row and whether this call wrote it, which is the one case
    with anything to tell the member's followers.

    Never twice: the table holds one live row per member and title, and a second
    press racing the first finds the row the first wrote. A row the member took
    back is not in the way: putting it back is a second gesture and gets a second
    row, so the first stays where it is, marked and dated, as the history and as
    whatever its note is still doing on other servers.

    The row is written in whatever transaction the caller holds, never in one of
    its own, so that the note its caller publishes is written with it.
    """
    entries = model.objects.live().filter(user=user, **title)
    entry = entries.first()
    if entry is not None:
        return entry, False
    try:
        entry = model.objects.create(
            user=user, visibility=default_for(user), source=source, **title
        )
    except IntegrityError:
        if transaction.get_connection().in_atomic_block:
            raise
        return entries.get(), False
    return entry, True


def unshelve(model, user, *, forget=False, **title):
    """Take ``title`` off ``user``'s watchlist, by the rule every shelf obeys.

    A slip caught inside the correction window is destroyed; past that the row is
    marked and kept. ``forget`` is the member asking for it to go anyway. See
    :mod:`moviebuff.shelf_rows`. Returns each row taken back and whether it was
    destroyed, for the caller to say so.
    """
    return [
        (entry, retract(entry, forget=forget))
        for entry in model.objects.live().filter(user=user, **title)
    ]
