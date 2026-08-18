"""Break a mark into the pieces a catalogue peer files it under.

A note says in prose what somebody did with a film or a show, and points at the
work itself in ``tag``. That is enough for a reader, and enough for another
catalogue to recognise the work — but not to record the mark: NeoDB reads the
work out of ``tag`` and the mark out of ``relatedWith``, and a note carrying
only the first is catalogued with nothing said about it.

A mark is three statements at most — where the work now stands, what it was
given, what was said about it — and they are the same three whether the work is
a film or a show. They are built here, once, for both: the two sides drifted
apart before by each spelling for itself what they were both saying.

Nothing here reads or writes a row. A mark that has been built into a note is
already everything a piece needs to know, so a piece is read off the note it
travels in and cannot end up saying something the note does not.
"""

from __future__ import annotations

# The catalogue types a peer reads out of ``tag``. Exactly one may appear on a
# note: at two, NeoDB cannot tell which work the mark is about and drops the
# post whole rather than guess.
MOVIE_TYPE = "Movie"
TVSHOW_TYPE = "TVShow"
TVSEASON_TYPE = "TVSeason"
TVEPISODE_TYPE = "TVEpisode"
CATALOGUE_TYPES = frozenset({MOVIE_TYPE, TVSHOW_TYPE, TVSEASON_TYPE, TVEPISODE_TYPE})

# Where a work stands on somebody's shelves, in the four words NeoDB's
# ``ShelfType`` uses. The TV side has always spoken them; the movie side says
# ``watched``/``watchlist`` in its own ``movieAction`` and translates here.
WIRE_WISHLIST = "wishlist"
WIRE_PROGRESS = "progress"
WIRE_COMPLETE = "complete"
WIRE_DROPPED = "dropped"
WIRE_STATES = frozenset({WIRE_WISHLIST, WIRE_PROGRESS, WIRE_COMPLETE, WIRE_DROPPED})

# The three statements a mark can make, in the vocabulary the reader dispatches
# on. A type it does not know is skipped, so an unknown one costs the mark only
# that statement — but the whole point is to use the ones it does know.
STATUS_TYPE = "Status"
RATING_TYPE = "Rating"
COMMENT_TYPE = "Comment"

# The scale this server grades on, said on every ``Rating`` rather than left to
# be guessed. A reader rescales a received grade from the bounds the piece
# declares, and assumes a scale of its own when they are missing — which is how
# a 3.5 out of 5 arrives as something else entirely. Nothing changes in the
# database: this describes the scale already stored, it does not impose one.
RATING_BEST = 5
RATING_WORST = 0


def catalogue_href(note: dict) -> str:
    """Return the address of the one catalogue entry a note's ``tag`` names."""
    for tag in note.get("tag") or []:
        if not isinstance(tag, dict) or tag.get("type") not in CATALOGUE_TYPES:
            continue
        href = tag.get("href")
        if isinstance(href, str) and href:
            return href
    return ""


def related_pieces(note: dict, status: str) -> list[dict]:
    """Return the ``relatedWith`` pieces a note carries its mark in.

    ``Status`` always: where the work stands is the whole of what a watchlist
    entry has to say, and the floor under everything else. ``Rating`` when a
    grade was given, ``Comment`` when something was written.

    A note naming no work gets none. A peer drops such a post before it looks
    for a mark at all, and pieces regarding nothing would only be noise on a
    wire that already carries the sentence.
    """
    work = catalogue_href(note)
    if not work or status not in WIRE_STATES:
        return []

    pieces = [_piece(note, STATUS_TYPE, work, status=status)]
    rating = note.get("rating")
    if isinstance(rating, int | float) and not isinstance(rating, bool):
        pieces.append(
            _piece(note, RATING_TYPE, work, value=rating, best=RATING_BEST, worst=RATING_WORST)
        )
    review = note.get("review")
    if isinstance(review, str) and review.strip():
        pieces.append(_piece(note, COMMENT_TYPE, work, content=review))
    return pieces


def attach_pieces(note: dict, status: str) -> None:
    """Put a mark's pieces on the note that carries it, when it has any.

    The one call both domains make. An empty ``relatedWith`` is left off rather
    than sent bare — a note that records nothing filable should read as a note,
    not as a mark whose pieces went missing.
    """
    pieces = related_pieces(note, status)
    if pieces:
        note["relatedWith"] = pieces


def _piece(note: dict, piece_type: str, work: str, **fields) -> dict:
    """Return one piece, wearing the note's own author, times and address."""
    note_id = note.get("id", "")
    piece = {
        # A fragment of the note rather than an address of its own: the
        # statement has no page here, and a reader that dereferences it still
        # lands on the note it was made in.
        "id": f"{note_id}#{piece_type.lower()}",
        "type": piece_type,
        "attributedTo": note.get("attributedTo", ""),
        "withRegardTo": work,
        "href": note_id,
        # Not optional the way the rest of a piece is: a reader reaches for
        # ``published`` without checking, and a piece without one is not
        # ignored, it takes the whole delivery down with it.
        "published": note.get("published", ""),
        **fields,
    }
    updated = note.get("updated")
    if updated:
        piece["updated"] = updated
    return piece
