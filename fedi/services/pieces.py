"""Break an entry into the pieces a catalogue peer files it under.

NeoDB reads the work from ``tag`` and the mark from ``relatedWith``.
"""

from __future__ import annotations

import re
import unicodedata
from html import unescape
from typing import NamedTuple

from django.core.exceptions import SuspiciousOperation
from django.utils.html import strip_tags
from django.utils.text import Truncator

from fedi.utils_remote import markup_within_reach

# How much of a warning is kept. It is a line above folded words, not a post.
WARNING_CHARS = 200

# Exactly one catalogue type may appear on a note's ``tag``: at two NeoDB drops the post whole.
MOVIE_TYPE = "Movie"
TVSHOW_TYPE = "TVShow"
TVSEASON_TYPE = "TVSeason"
TVEPISODE_TYPE = "TVEpisode"
CATALOGUE_TYPES = frozenset({MOVIE_TYPE, TVSHOW_TYPE, TVSEASON_TYPE, TVEPISODE_TYPE})

# The shelf NeoDB files a work's document under; a document without one is taken for something
# else (a BookWyrm book, say) and refused.
MOVIE_CATEGORY = "movie"
TV_CATEGORY = "tv"

# The catalogue is asked without a language, i.e. in English, so a peer is told that.
CATALOGUE_LOCALE = "en"


def labelled(text: str) -> list[dict]:
    """Wrap a string as the labelled list a catalogue reads a title or a blurb from.

    A catalogue keeps no bare title, so a work it cannot match was stored with none.
    """
    return [{"lang": CATALOGUE_LOCALE, "text": text}]


# Where a work stands, in the four words of NeoDB's ``ShelfType``; the movie side says
# ``watched``/``watchlist`` in its own ``movieAction`` and translates here.
WIRE_WISHLIST = "wishlist"
WIRE_PROGRESS = "progress"
WIRE_COMPLETE = "complete"
WIRE_DROPPED = "dropped"
WIRE_STATES = frozenset({WIRE_WISHLIST, WIRE_PROGRESS, WIRE_COMPLETE, WIRE_DROPPED})

# The three statements an entry can make, as the reader dispatches on them; an unknown type is
# skipped.
STATUS_TYPE = "Status"
RATING_TYPE = "Rating"
COMMENT_TYPE = "Comment"

# The scale we grade on, said on every ``Rating`` (a reader assumes its own). The floor is half
# a star, not zero: a lower one shifted low grades (NeoDB's 5 on 1..10 arrived as two).
RATING_BEST = 5
RATING_WORST = 0.5
# A grade with no scale is read on ours but as wide as the column holds: a bare zero means the
# bottom of the scale, not no grade.
RATING_UNSCALED_WORST = 0


def as_int(value) -> int | None:
    """Read a whole number out of whatever a peer sent, or nothing."""
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def listed(carried) -> list[dict]:
    """Return what a peer sent as a list, whether it sent one or a list of them.

    A catalogue sends one object or a list; reading one shape alone loses entries.
    """
    if isinstance(carried, dict):
        carried = [carried]
    if not isinstance(carried, list):
        return []
    return [item for item in carried if isinstance(item, dict)]


def external_urls(data: dict) -> list[str]:
    """Return the addresses a catalogue object lists for the same title."""
    return [
        resource["url"]
        for resource in listed(data.get("external_resources"))
        if isinstance(resource.get("url"), str)
    ]


def tags_in(note: dict) -> list[dict]:
    return listed(note.get("tag"))


def type_of(item: dict) -> str:
    """Return the type a peer's object says it is; one that is not a word is none."""
    kind = item.get("type")
    return kind if isinstance(kind, str) else ""


def catalogue_tag(note: dict) -> dict:
    """Return the one catalogue entry a note's ``tag`` names, if it names one."""
    for tag in tags_in(note):
        if type_of(tag) not in CATALOGUE_TYPES:
            continue
        if isinstance(tag.get("href"), str) and tag["href"]:
            return tag
    return {}


def catalogue_href(note: dict) -> str:
    """Return the address of the one catalogue entry a note's ``tag`` names."""
    return catalogue_tag(note).get("href", "")


def tag_image(note: dict) -> str:
    """Return the cover a catalogue peer hangs on the work its note names.

    The only picture such a note carries: a catalogue draws the work's card.
    """
    image = catalogue_tag(note).get("image")
    if isinstance(image, dict):
        image = image.get("url")
    return image if isinstance(image, str) else ""


def related_pieces(note: dict, status: str) -> list[dict]:
    """Return the ``relatedWith`` pieces a note carries its entry in.

    An episode's note goes under its season (NeoDB refuses an episode).
    """
    work = catalogue_href(note)
    identity = note.get("tv")
    of_an_episode = isinstance(identity, dict) and identity.get("type") == "episode"
    if of_an_episode:
        status = identity.get("stands") or ""
    if not work or status not in WIRE_STATES:
        return []

    pieces = [_piece(note, STATUS_TYPE, work, status=status)]
    if of_an_episode:
        return pieces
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
    """Put an entry's pieces on the note that carries it, when it has any.

    An empty ``relatedWith`` is left off rather than sent bare.
    """
    pieces = related_pieces(note, status)
    if pieces:
        note["relatedWith"] = pieces


def _piece(note: dict, piece_type: str, work: str, **fields) -> dict:
    """Return one piece, wearing the note's own author, times and address."""
    note_id = note.get("id", "")
    piece = {
        # A fragment of the note, not an address of its own: the statement has no page here.
        "id": f"{note_id}#{piece_type.lower()}",
        "type": piece_type,
        "attributedTo": note.get("attributedTo", ""),
        "withRegardTo": work,
        "href": note_id,
        # Required: a reader reaches for ``published`` unchecked, and a piece without one takes
        # the whole delivery down.
        "published": note.get("published", ""),
        **fields,
    }
    updated = note.get("updated")
    if updated:
        piece["updated"] = updated
    return piece


# --- Reading an entry back ---------------------------------------------------

# Where a catalogue peer puts what somebody wrote: ``Comment`` accompanies a mark, ``Review``
# stands alone; both are the mark's text, and the first of a note wins.
REVIEW_TYPE = "Review"
TEXT_TYPES = (COMMENT_TYPE, REVIEW_TYPE)


class Mark(NamedTuple):
    """What a note's pieces say, in the terms this server stores them in."""

    status: str = ""
    rating: float | None = None
    review: str = ""
    # The work the pieces regard, as the address the peer names it by.
    work: str = ""


def pieces_in(note: dict) -> list[dict]:
    """Return the pieces a note carries, whether it sent one or a list of them (see
    :func:`listed`).
    """
    return listed(note.get("relatedWith"))


# A list travels as a ``Shelf`` among a note's pieces; NeoDB's own shelves (watched, wished
# for…) are the same type, told apart by the ``shelfType`` they alone carry.
SHELF_TYPE = "Shelf"
SHELF_ITEM_TYPE = "ShelfItem"
SHELF_KIND_FIELD = "shelfType"


# What a list's name is held to here, as ``FediRemoteList.name``.
LIST_NAME_MAX = 255

# Control characters but tab and newline (PostgreSQL refuses NUL), and marks that steer text:
# zero-width, BOM, bidi overrides. Joiners stay (emoji, Persian, Indic).
_HIDDEN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u202a-\u202e\u2060\u2066-\u2069\ufeff]")

_UNSEEN = frozenset({"Cc", "Cf", "Zs", "Zl", "Zp"})
# Draws as nothing whatever its category: Unicode's Default_Ignorable_Code_Point (Hangul
# fillers, variation selectors, tags…) and the blank Braille cell, inclusive ranges.
_UNDRAWN = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x2800, 0x2800),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)


def plain_text(value, limit: int) -> str:
    """Return ``value`` as plain text this server may store and draw, cut to ``limit``.

    Text that would draw as nothing is ``""``, so a stand-in (a list's address) is drawn.
    """
    if not isinstance(value, str):
        return ""
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = _HIDDEN.sub("", value).strip()[:limit]
    return value if any(_drawn(char) for char in value) else ""


def _drawn(char: str) -> bool:
    point = ord(char)
    if any(first <= point <= last for first, last in _UNDRAWN):
        return False
    return unicodedata.category(char) not in _UNSEEN


def list_name(envelope: dict) -> str:
    """Return the name a list's envelope gives it, as it is kept and drawn here."""
    return plain_text(envelope.get("name"), LIST_NAME_MAX)


def list_envelope_in(note: dict) -> dict:
    """Return the list a note carries (NeoDB's ``Shelf`` without a ``shelfType``), or ``{}``.

    NeoDB's dispatch rule: never read off the note's type, a list rides in an ordinary ``Note``.
    """
    for piece in pieces_in(note):
        if (
            piece.get("type") == SHELF_TYPE
            and SHELF_KIND_FIELD not in piece
            and isinstance(piece.get("id"), str)
        ):
            return piece
    return {}


# A card reads a note's mark several times over, and a megabyte of note holds tens of thousands
# of pieces. A note says what it has to say in a handful.
MARK_PIECES_MAX = 32


def mark_in(note: dict) -> Mark:
    """Return the mark a note's pieces make, or an empty one when they make none.

    The first statement of each kind stands: a repeating peer does not grade twice.
    """
    status, rating, work = "", None, ""
    texts: dict[str, str] = {}
    for piece in pieces_in(note)[:MARK_PIECES_MAX]:
        piece_type = piece.get("type")
        if piece_type == STATUS_TYPE and not status:
            declared = piece.get("status")
            if isinstance(declared, str) and declared in WIRE_STATES:
                status = declared
        elif piece_type == RATING_TYPE and rating is None:
            rating = _graded(piece)
        elif piece_type in TEXT_TYPES and piece_type not in texts:
            texts[piece_type] = _written(piece)
        if not work:
            regarding = piece.get("withRegardTo")
            work = regarding if isinstance(regarding, str) else ""
    return Mark(status, rating, texts.get(COMMENT_TYPE) or texts.get(REVIEW_TYPE, ""), work)


def _graded(piece: dict) -> float | None:
    """Return a piece's grade on the scale this server stores, or nothing.

    Rescaled from the piece's bounds (an 8 of 10 is not an 8 of 5); omitted bounds are ours.
    """
    value = _number(piece.get("value"))
    if value is None:
        return None
    best = _number(piece.get("best"))
    worst = _number(piece.get("worst"))
    if best is None or worst is None or best <= worst:
        return value if RATING_UNSCALED_WORST <= value <= RATING_BEST else None
    held = min(max(value, worst), best)
    scaled = RATING_WORST + (held - worst) * (RATING_BEST - RATING_WORST) / (best - worst)
    # Half a star is the smallest grade anybody gives here, and four fifths of one is a grade
    # no member could have entered.
    return round(scaled * 2) / 2


def _number(value) -> float | None:
    """Read a number out of whatever a peer sent. ``True`` is not one."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def markup_stripped(markup: str) -> str:
    """Return a peer's markup with its tags off, or nothing when Django refuses it.

    Django refuses deep nesting (a 400 for the page) and a huge attribute number raises.
    """
    try:
        return strip_tags(markup_within_reach(markup))
    except (SuspiciousOperation, ValueError):
        return ""


def content_warning(obj) -> str:
    """Return the warning a note's author put over its words, as plain text.

    Remote data: markup is dropped and a non-string is none.
    """
    summary = obj.get("summary") if isinstance(obj, dict) else None
    if not isinstance(summary, str):
        return ""
    text = " ".join(unescape(markup_stripped(summary)).split())
    return Truncator(text).chars(WARNING_CHARS)


def _written(piece: dict) -> str:
    """Return what a piece says, as the plain text this server keeps it as.

    A review's markup comes off here: escaped on display, a second escaping would show it raw.
    """
    content = piece.get("content")
    return markup_stripped(content).strip() if isinstance(content, str) else ""
