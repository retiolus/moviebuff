"""Another account's watchlist read against the reader's own, to choose what to watch together."""

from __future__ import annotations

from movies.models import Watchlist
from tv.selectors import watchlisted_shows

from .shelves import MOVIE, POSTERS_PER_PAGE, SERIES, card_key, watchlist_cards

# The values of ?compare= on another account's watchlist.
IN_COMMON = "common"
ONLY_THEIRS = "theirs"
ONLY_YOURS = "yours"
COMPARISONS = (IN_COMMON, ONLY_THEIRS, ONLY_YOURS)


def watchlist_keys(user) -> set[str]:
    """The keys of every card on a member's whole watchlist, without drawing a card."""
    rows = Watchlist.objects.live().filter(user=user).values_list("movie_id", flat=True)
    return {card_key(MOVIE, pk) for pk in rows} | {
        card_key(SERIES, pk) for pk in watchlisted_shows(user)
    }


def compared(request, theirs: list[dict]) -> tuple[list[dict], dict | None]:
    """Read another account's watchlist against the reader's own.

    ``theirs`` must already be narrowed to what the reader may see: nothing else
    reaches a count. Return the cards ``?compare=`` asks for and the comparison,
    or ``None`` for a visitor or when nothing is in common.
    """
    reader = request.user
    if not reader.is_authenticated or not theirs:
        return theirs, None
    held = watchlist_keys(reader)
    shown = {card["key"] for card in theirs}
    common = [card for card in theirs if card["key"] in held]
    if not common:
        return theirs, None
    counts = {
        IN_COMMON: len(common),
        ONLY_THEIRS: len(theirs) - len(common),
        ONLY_YOURS: len(held - shown),
    }
    asked = request.GET.get("compare", "")
    if asked not in COMPARISONS or not counts[asked]:
        asked = ""
    if asked == IN_COMMON:
        cards = common
    elif asked == ONLY_THEIRS:
        cards = [card for card in theirs if card["key"] not in held]
    elif asked == ONLY_YOURS:
        cards = [card for card in watchlist_cards(reader) if card["key"] not in shown]
    else:
        cards = theirs
    comparison = {
        "asked": asked,
        "counts": counts,
        "links": {
            "whole": _side_address(request, ""),
            **{side: _side_address(request, side) for side in COMPARISONS},
        },
        "strip": common[:POSTERS_PER_PAGE],
    }
    return cards, comparison


def _side_address(request, side: str) -> str:
    """Return this address reading ``side`` from its first page, everything else kept."""
    query = request.GET.copy()
    for key in ("page", "compare"):
        query.pop(key, None)
    if side:
        query["compare"] = side
    return f"?{query.urlencode()}"
