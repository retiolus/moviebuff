"""Break an entry into the pieces a catalogue peer files it under.

A note says in prose what somebody did with a film or a show, and points at the
work itself in ``tag``. That is enough for a reader, and enough for another
catalogue to recognise the work — but not to record the mark: NeoDB reads the
work out of ``tag`` and the mark out of ``relatedWith``, and a note carrying
only the first is catalogued with nothing said about it.

An entry is three statements at most — where the work now stands, what it was
given, what was said about it — and they are the same three whether the work is
a film or a show. They are built here, once, for both: the two sides drifted
apart before by each spelling for itself what they were both saying.

It reads as well as it writes. A catalogue peer says in its pieces what this
server says in fields of its own, so a note arriving with an entry only there is
read back here into the same three statements — and one shared vocabulary means
a grade cannot go out on one scale and come in on another.

Nothing here reads or writes a row. An entry that has been built into a note is
already everything a piece needs to know, so a piece is read off the note it
travels in and cannot end up saying something the note does not.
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

# The catalogue types a peer reads out of ``tag``. Exactly one may appear on a
# note: at two, NeoDB cannot tell which work the note is about and drops the
# post whole rather than guess.
MOVIE_TYPE = "Movie"
TVSHOW_TYPE = "TVShow"
TVSEASON_TYPE = "TVSeason"
TVEPISODE_TYPE = "TVEpisode"
CATALOGUE_TYPES = frozenset({MOVIE_TYPE, TVSHOW_TYPE, TVSEASON_TYPE, TVEPISODE_TYPE})

# The shelf a catalogue files a work's document under, in NeoDB's own words. It
# takes a document without one for something other than a catalogue's item, a
# BookWyrm book say, and refuses it: the work is then nothing it can file an
# entry against.
MOVIE_CATEGORY = "movie"
TV_CATEGORY = "tv"

# What language the titles this server holds are in. The catalogue is asked
# without a language, which is to say in English, so that is what a peer is told
# rather than left to guess.
CATALOGUE_LOCALE = "en"


def labelled(text: str) -> list[dict]:
    """Wrap a string as the labelled list a catalogue reads a title or a blurb from.

    A catalogue keeps no bare title: the field it copies onto the thing it stores
    is this list, and the plain one is left out of its copy list on purpose. So a
    work it cannot match against something it already holds — a season, before
    its own address travelled with it — was stored with no title whatsoever.
    """
    return [{"lang": CATALOGUE_LOCALE, "text": text}]


# Where a work stands on somebody's shelves, in the four words NeoDB's
# ``ShelfType`` uses. The TV side has always spoken them; the movie side says
# ``watched``/``watchlist`` in its own ``movieAction`` and translates here.
WIRE_WISHLIST = "wishlist"
WIRE_PROGRESS = "progress"
WIRE_COMPLETE = "complete"
WIRE_DROPPED = "dropped"
WIRE_STATES = frozenset({WIRE_WISHLIST, WIRE_PROGRESS, WIRE_COMPLETE, WIRE_DROPPED})

# The three statements an entry can make, in the vocabulary the reader dispatches
# on. A type it does not know is skipped, so an unknown one costs the entry only
# that statement — but the whole point is to use the ones it does know.
STATUS_TYPE = "Status"
RATING_TYPE = "Rating"
COMMENT_TYPE = "Comment"

# The scale this server grades on, said on every ``Rating`` rather than left to
# be guessed. A reader rescales a received grade from the bounds the piece
# declares, and assumes a scale of its own when they are missing — which is how
# a 3.5 out of 5 arrives as something else entirely. Nothing changes in the
# database: this describes the scale already stored, it does not impose one.
#
# The floor is half a star, which is the smallest grade the form here offers —
# not zero, which no member can give. A scale is declared by its ends and both
# sides rescale from them, so a floor half a star below the real one dragged
# every grade in the bottom half of the scale down by half a star, each way:
# NeoDB grades on 1..10 half stars, and their 5 — two and a half stars on their
# own page — arrived here as two, while our half star left as their one.
RATING_BEST = 5
RATING_WORST = 0.5
# What a grade stated with no scale at all may be. Read on this server's scale,
# but as wide as the column holds rather than as narrow as the form offers: a
# peer that says nothing but zero means the bottom of the scale, and reading
# that as no grade at all would lose a grade to a scale it never claimed.
RATING_UNSCALED_WORST = 0


def as_int(value) -> int | None:
    """Read a whole number out of whatever a peer sent, or nothing."""
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def listed(carried) -> list[dict]:
    """Return what a peer sent as a list, whether it sent one or a list of them.

    A catalogue writes a single object where it has one thing to say and a list
    where it has several — ``tag`` one way, ``relatedWith`` the other, and each
    of them the other way on a different post. Reading either shape as only the
    one this server happens to write is how an entry, or the work it is about,
    goes missing without a word.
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
    """Return the tags a note carries."""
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

    The only picture such a note carries: a catalogue draws the work's own card
    rather than attaching a poster to the post, so without this an entry from one
    is a card with a hole where the film should be.
    """
    image = catalogue_tag(note).get("image")
    if isinstance(image, dict):
        image = image.get("url")
    return image if isinstance(image, str) else ""


def related_pieces(note: dict, status: str) -> list[dict]:
    """Return the ``relatedWith`` pieces a note carries its entry in.

    ``Status`` always: where the work stands is the whole of what a watchlist
    entry has to say, and the floor under everything else. ``Rating`` when a
    grade was given, ``Comment`` when something was written.

    An episode's note is filed under its season, since a catalogue files no
    episode (NeoDB refuses one outright): it says where the season stands, read
    off the ``stands`` the note carries, and nothing else — a grade or words
    about one episode are not the season's.

    A note naming no work gets none. A peer drops such a post before it looks
    at its pieces at all, and pieces regarding nothing would only be noise on a
    wire that already carries the sentence.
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

    The one call both domains make. An empty ``relatedWith`` is left off rather
    than sent bare — a note that records nothing filable should read as a note,
    not as an entry whose pieces went missing.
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


# --- Reading an entry back ---------------------------------------------------

# Where a catalogue peer puts what somebody wrote. ``Comment`` accompanies a
# mark, ``Review`` is a piece of writing standing on its own; both are, to a
# reader here, the text of the mark, and a note carrying the two is read off the
# first.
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
    """Return the pieces a note carries, whether it sent one or a list of them.

    See :func:`listed`: a catalogue is free to send either shape, and does.
    """
    return listed(note.get("relatedWith"))


# A list travels the way NeoDB carries a collection: as a ``Shelf`` among a
# note's pieces. NeoDB sends its own shelves (watched, wished for…) as the same
# type, told apart by the ``shelfType`` they alone carry.
SHELF_TYPE = "Shelf"
SHELF_ITEM_TYPE = "ShelfItem"
SHELF_KIND_FIELD = "shelfType"


# What a list's name is held to here, as ``FediRemoteList.name``.
LIST_NAME_MAX = 255

# Control characters but tab and newline, C1 included: PostgreSQL refuses NUL in
# text, and the rest have no business in a name or a note. With them the marks
# that only steer the text around them: zero-width space, word joiner and BOM,
# and the bidi embeddings, overrides and isolates, which turn a name around.
# Joiners stay: emoji sequences and Persian and Indic words are spelled with them.
_HIDDEN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u202a-\u202e\u2060\u2066-\u2069\ufeff]")

_UNSEEN = frozenset({"Cc", "Cf", "Zs", "Zl", "Zp"})
# What draws as nothing whatever its category says: Unicode's
# Default_Ignorable_Code_Point (Hangul fillers, variation selectors, tags…)
# and the blank Braille cell, inclusive ranges.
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

    A text that would draw as nothing is ``""``, so that whatever stands in for a
    missing one (a list's address for its name) is drawn instead of an empty link.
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
    """Return the list a note carries — NeoDB's ``Shelf`` without a ``shelfType`` — or ``{}``.

    NeoDB's own dispatch rule, and what this server sends. Never read off the
    note's type: a list rides in an ordinary ``Note``, whatever its title says.
    """
    for piece in pieces_in(note):
        if (
            piece.get("type") == SHELF_TYPE
            and SHELF_KIND_FIELD not in piece
            and isinstance(piece.get("id"), str)
        ):
            return piece
    return {}


# A card reads a note's mark several times over, and a megabyte of note holds tens of
# thousands of pieces. A note says what it has to say in a handful.
MARK_PIECES_MAX = 32


def mark_in(note: dict) -> Mark:
    """Return the mark a note's pieces make, or an empty one when they make none.

    The first statement of each kind stands: a note is one mark, and a peer
    repeating itself does not get to grade a film twice.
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

    A peer grades on the scale its piece declares, and this is where that scale
    becomes ours: an 8 out of 10 read as an 8 out of 5 is not a grade at all,
    which is why one used to be dropped. Bounds a piece leaves out are taken to
    be this server's own rather than guessed at — that is what a peer speaking
    the same vocabulary means by them, and the reading a bare grade already got.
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
    # Half a star is the smallest grade anybody gives here, and four fifths of
    # one is a grade no member could have entered.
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

    Django refuses markup nested deep enough to cost it the time to strip, with
    an exception answered as a 400 for the whole page drawing it. Below that depth
    it strips again and again, seconds a call over a megabyte, and a card asks
    several times. A number in an attribute past what Python will read as one raises
    too, and takes the page down the same way.
    """
    try:
        return strip_tags(markup_within_reach(markup))
    except (SuspiciousOperation, ValueError):
        return ""


def content_warning(obj) -> str:
    """Return the warning a note's author put over its words, as plain text.

    The ``summary`` Mastodon and its kin show in place of the words until the
    reader asks for them. Remote data: whatever markup it carries is dropped,
    and a warning that is not a string is none at all.
    """
    summary = obj.get("summary") if isinstance(obj, dict) else None
    if not isinstance(summary, str):
        return ""
    text = " ".join(unescape(markup_stripped(summary)).split())
    return Truncator(text).chars(WARNING_CHARS)


def _written(piece: dict) -> str:
    """Return what a piece says, as the plain text this server keeps it as.

    A comment travels as text and a review as markup; both are stored as text
    and escaped where they are shown, so the markup comes off here rather than
    being shown raw by a second escaping.
    """
    content = piece.get("content")
    return markup_stripped(content).strip() if isinstance(content, str) else ""
