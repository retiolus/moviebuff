"""The language a note's words are labelled with: one bare primary subtag, or Akkoma drops it."""

from __future__ import annotations

from moviebuff.languages import base_language

CONTENT_MAP = "contentMap"

# In the order Mastodon and NeoDB look.
_LABELLED = (CONTENT_MAP, "nameMap", "summaryMap")


def labelled(content: str, language: str) -> dict:
    """Return the ``contentMap`` a note carries ``content`` under, or nothing without a language.

    Never a guess: every server that reads the label filters by it.
    """
    if not content or not language:
        return {}
    return {CONTENT_MAP: {language: content}}


def language_of(obj: dict) -> str:
    """Return the language a peer's note says its words are in, ``""`` when it says none.

    ``@language`` in the context is left unread, as Mastodon and NeoDB leave it.
    """
    for field in _LABELLED:
        labels = obj.get(field)
        if isinstance(labels, dict) and labels:
            return base_language(next(iter(labels)))
    return ""
