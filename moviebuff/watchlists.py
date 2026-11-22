"""Put a title on a watchlist and take it off, written once for films and series."""

from django.db import IntegrityError, transaction

from moviebuff.shelf_rows import retract
from moviebuff.viewings import SOURCE_MANUAL
from moviebuff.visibility import default_for


def shelve(model, user, *, source=SOURCE_MANUAL, **title):
    """Put ``title`` on ``user``'s watchlist, unless it is there already.

    Returns the live row and whether this call wrote it; a racing press finds the first's row.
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
    """Take ``title`` off ``user``'s watchlist, by the rule of :mod:`moviebuff.shelf_rows`.

    ``forget`` destroys the row even past the correction window; returns each row and if it went.
    """
    return [
        (entry, retract(entry, forget=forget))
        for entry in model.objects.live().filter(user=user, **title)
    ]
