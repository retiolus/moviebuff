"""The words a note is filed under, spelled the one way they are looked up.

Kept apart from everything else about notes because the models read it while
they are being defined, and nothing that imports a model can be imported then.
"""

from __future__ import annotations

import unicodedata

# How much of a note's hashtags is kept to find it by. A post stuffed with words
# is filed under the first of them, not refused a place.
HASHTAGS_MAX = 500


def hashtag_key(name: str) -> str:
    """Return the one spelling a hashtag is filed and looked up under.

    ``#Movie``, ``movie`` and a full-width ``ｍｏｖｉｅ`` are one word to whoever
    typed them, and Mastodon files them together the same way.
    """
    return unicodedata.normalize("NFKC", name).strip().lstrip("#").casefold()


def filed_under(note) -> str:
    """Return the hashtags a note declares, as the column that finds it by word.

    Space-separated and space-framed, so a lookup for `` movie `` never matches
    ``movies``. Read off the ``tag`` array only: a ``#word`` in the text that
    nothing declares is filed nowhere, on this server as on any other.
    """
    tags = note.get("tag") if isinstance(note, dict) else None
    if isinstance(tags, dict):
        tags = [tags]
    if not isinstance(tags, list):
        return ""
    keys: list[str] = []
    for tag in tags:
        if not isinstance(tag, dict) or tag.get("type") != "Hashtag":
            continue
        name = tag.get("name")
        key = hashtag_key(name) if isinstance(name, str) else ""
        if not key or any(ch.isspace() for ch in key) or key in keys:
            continue
        if len(" ".join([*keys, key])) + 2 > HASHTAGS_MAX:
            break
        keys.append(key)
    return f" {' '.join(keys)} " if keys else ""
