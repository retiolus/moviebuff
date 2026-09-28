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
"""

from __future__ import annotations

from html import unescape

from django.utils.html import strip_tags
from django.utils.text import Truncator

from tv.spoilers import positions

# How much of a warning is drawn. It is a line above folded words, not a post.
WARNING_CHARS = 200


def content_warning(obj) -> str:
    """Return the warning a note's author put over its words, as plain text.

    Remote data: whatever markup it carries is dropped, and a warning that is
    not a string is none at all.
    """
    summary = obj.get("summary") if isinstance(obj, dict) else None
    if not isinstance(summary, str):
        return ""
    text = " ".join(unescape(strip_tags(summary)).split())
    return Truncator(text).chars(WARNING_CHARS)


def _about(card) -> tuple[int | None, int | None]:
    """Return the season and episode a card is about, the furthest when it spans several."""
    details = card.get("details") or {}
    spans = details.get("episode_spans") or []
    if spans:
        last = max(spans, key=lambda span: (span["season_number"], span["last"]))
        return last["season_number"], last["last"]
    if card.get("kind") == "episode":
        return details.get("season_number"), details.get("episode_number")
    if card.get("kind") == "season":
        return details.get("season_number"), None
    return None, None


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
        position = reached.get(card.get("show_id"))
        if position is None or _written_by(card, user):
            continue
        season, episode = _about(card)
        if position.is_behind(season, episode):
            card["spoiler"] = {"at": position.label}
            _unname(card)


def _unname(card):
    """Drop the episode's name from a card, wherever the card writes it.

    A name can give an episode away on its own, and it is written beside the
    number on the chip and after it in the headline, which titles the post's
    own page and labels the poster.
    """
    details = card.get("details") or {}
    if card.get("kind") != "episode" or not details.get("episode_code"):
        return
    card["details"] = {**details, "episode_name": ""}
    # Written again rather than cut: the headline names the episode in the
    # reader's language, which is not always the name the chip carries.
    card["headline"] = f"{card.get('title') or ''} {details['episode_code']}".strip()
