"""Fold what a card says about an episode the reader has not reached yet.

The card still says who posted, about which series, which episode and with
what grade — enough to know the post is there and to come back to it. What is
folded is what can give the episode away: the words, the episode's name, and
the conversation under it.

Only for a reader who asked to be spared (see ``UserProfile.hides_spoilers``),
only on a series they are watching or mean to watch (see :mod:`tv.spoilers`),
and never over their own posts.
"""

from __future__ import annotations

from tv.spoilers import positions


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
