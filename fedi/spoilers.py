"""Fold what a card says about an episode the reader has not reached yet.

Also what its author folded themselves: a content warning is the ``summary``
of a note, the line Mastodon and its kin show in place of the words until the
reader asks for them. It was dropped on the way in and the words drawn in the
clear, which undid the one thing its author asked of every reader.

The card still says who posted, about which series, which episode and with
what grade — enough to know the post is there and to come back to it. What is
folded is what can give the episode away: the words, the episode's name, and
the conversation under it.

Only for a reader who asked to be spared (see ``UserProfile.hides_spoilers``),
only on a series they are watching or mean to watch (see :mod:`tv.spoilers`),
and never over their own posts.

And what a peer's author folded inside their own words, in a list's notes and
description: see :func:`folded_marks`.
"""

from __future__ import annotations

from html import unescape

from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import SafeString
from django.utils.text import Truncator
from django.utils.translation import gettext as _

from fedi.services.pieces import markup_stripped
from fedi.utils import costing_only_the_note
from tv.spoilers import positions

from .services.tv import (
    ensure_subject_from_note,
    level_of,
    show_of,
    tv_spoiler_label,
    watched_spans_of,
)

# How much of a warning is drawn. It is a line above folded words, not a post.
WARNING_CHARS = 200

# NeoDB's marks around words that give something away, in a note and in a
# collection's description: its authors use them to hide an ending.
FOLD_OPENS, FOLD_CLOSES = ">!", "!<"


def folded_marks(text: str) -> SafeString:
    """Return ``text`` escaped, each stretch between NeoDB's marks folded under "Spoiler".

    Read as NeoDB reads the marks: one left open folds the rest of the text, so
    a slip of the author's never shows what they meant to hide. A fold opens
    without a script and is reached by keyboard.
    """
    pieces = []
    rest = text
    while True:
        shown, opened, rest = rest.partition(FOLD_OPENS)
        pieces.append(escape(shown))
        if not opened:
            break
        hidden, _closed, rest = rest.partition(FOLD_CLOSES)
        pieces.append(
            format_html(
                '<details class="spoiler"><summary>{}</summary>{}</details>',
                _("Spoiler"),
                hidden,
            )
        )
    return format_html_join("", "{}", ((piece,) for piece in pieces))


def content_warning(obj) -> str:
    """Return the warning a note's author put over its words, as plain text.

    Remote data: whatever markup it carries is dropped, and a warning that is
    not a string is none at all.
    """
    summary = obj.get("summary") if isinstance(obj, dict) else None
    if not isinstance(summary, str):
        return ""
    text = " ".join(unescape(markup_stripped(summary)).split())
    return Truncator(text).chars(WARNING_CHARS)


def _furthest(spans) -> tuple[int, int]:
    last = max(spans, key=lambda span: (span["season_number"], span["last"]))
    return last["season_number"], last["last"]


def _about(card) -> tuple[int | None, int | None, int | None]:
    """Return the series, season and episode a card is about.

    The furthest episode when a sitting spans several. An answer is about what
    the post it hangs from is about: a reply under a finale, drawn in a feed as
    a card of its own, talks about the finale.
    """
    if card.get("show_id") is None:
        return _about_answered(card)
    details = card.get("details") or {}
    if details.get("furthest_episode"):
        return card["show_id"], *details["furthest_episode"]
    if card.get("kind") == "episode":
        return card["show_id"], details.get("season_number"), details.get("episode_number")
    if card.get("kind") == "season":
        return card["show_id"], details.get("season_number"), None
    return None, None, None


def _about_answered(card) -> tuple[int | None, int | None, int | None]:
    note = (card.get("answering") or {}).get("note")
    # Resolved from what is held, never fetched: this is a page being drawn.
    subject = ensure_subject_from_note(note) if note else None
    if subject is None:
        return None, None, None
    level = level_of(subject)
    show = show_of(subject, level)
    spans = watched_spans_of(note)
    if spans:
        return show.id, *_furthest(spans)
    if level == "episode":
        return show.id, subject.season.season_number, subject.episode_number
    if level == "season":
        return show.id, subject.season_number, None
    return None, None, None


def _written_by(card, user) -> bool:
    author = card.get("author") or {}
    return bool(author.get("is_local")) and author.get("handle") == f"@{user.username}"


def guard(cards, user):
    """Mark each card that is past where ``user`` stands, with where they stand.

    ``card["spoiler"]`` is left empty on every other card, so a template reads
    one key whatever the reader.
    """
    cards = [card for card in cards if card]
    for card in cards:
        card["spoiler"] = {}
    profile = getattr(user, "userprofile", None) if user.is_authenticated else None
    if not getattr(profile, "hides_spoilers", False):
        return
    reached = positions(user)
    if not reached:
        return
    for card in cards:
        if _written_by(card, user):
            continue
        placed = False
        with costing_only_the_note({"id": card.get("note_id")}):
            _fold_if_past(card, reached)
            placed = True
        if not placed:
            _fold_unplaced(card)


def _fold_if_past(card, reached):
    show_id, season, episode = _about(card)
    position = reached.get(show_id)
    if position is not None and position.is_behind(season, episode):
        card["spoiler"] = position.where()
        _unname(card)


def _fold_unplaced(card):
    """Fold a card that could not be placed: the reader asked to be spared, not to be sure.

    What is folded can only be a post nobody could read a place off, so this costs
    a click on a post that is odd anyway. The title it answers goes too, since that
    is what could not be read and might name the episode.
    """
    card["spoiler"] = {"unplaced": True}
    if card.get("answering"):
        card["answering"] = {**card["answering"], "title": ""}


def _unname(card):
    """Drop the episode's name from a card, wherever the card writes it.

    A name can give an episode away on its own, and it is written beside the
    number on the chip and after it in the headline, which titles the post's
    own page and labels the poster — and, on an answer, in the line above it
    naming what the conversation is about.
    """
    _unname_answered(card)
    details = card.get("details") or {}
    if card.get("kind") != "episode" or not details.get("episode_code"):
        return
    card["details"] = {**details, "episode_name": ""}
    # Written again rather than cut: the headline names the episode in the
    # reader's language, which is not always the name the chip carries.
    card["headline"] = f"{card.get('title') or ''} {details['episode_code']}".strip()


def _unname_answered(card):
    answering = card.get("answering") or {}
    note = answering.get("note")
    subject = ensure_subject_from_note(note) if note and answering.get("title") else None
    if subject is not None:
        card["answering"] = {
            **answering,
            "title": tv_spoiler_label(subject, level_of(subject)),
        }
