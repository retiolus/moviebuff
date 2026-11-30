"""Hashtag spelling, shared by the models, so it must not import any model."""

from __future__ import annotations

import unicodedata

# Hashtags kept to find a note by: a post stuffed with words keeps the first ones.
HASHTAGS_MAX = 500


def hashtag_key(name: str) -> str:
    """Return the one spelling a hashtag is filed and looked up under.

    ``#Movie``, ``movie`` and full-width ``ｍｏｖｉｅ`` are one word, as on Mastodon.
    """
    return unicodedata.normalize("NFKC", name).strip().lstrip("#").casefold()


def filed_under(note) -> str:
    """Return the hashtags a note declares, as the column that finds it by word.

    Space-framed so `` movie `` never matches ``movies``; only the ``tag`` array counts.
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
