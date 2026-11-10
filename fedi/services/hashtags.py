"""Hashtags the moderators took off this server's hashtag pages.

Read on every hashtag page, written a few times a year: the keys are kept in
the cache, and whoever writes a :class:`~fedi.models.FediHiddenHashtag` row
forgets them once the write is committed (:func:`forget_hidden_hashtags`).
"""

from __future__ import annotations

from django.core.cache import cache
from django.db import transaction

from fedi.hashtags import hashtag_key
from fedi.models import FediHiddenHashtag

HIDDEN_HASHTAGS_KEY = "fedi:hidden-hashtags:v1"
# A ceiling, not the way a change is seen: a write forgets the cache at once.
HIDDEN_HASHTAGS_TTL = 24 * 60 * 60


def hidden_hashtags() -> frozenset[str]:
    """The keys of the hashtags whose page lists nothing here."""
    keys = cache.get(HIDDEN_HASHTAGS_KEY)
    if keys is None:
        keys = list(FediHiddenHashtag.objects.values_list("key", flat=True))
        cache.set(HIDDEN_HASHTAGS_KEY, keys, HIDDEN_HASHTAGS_TTL)
    return frozenset(keys)


def forget_hidden_hashtags() -> None:
    """Drop the cached keys once the transaction writing them commits.

    Not before: a page read in between would cache the list as it was and keep
    it for a day.
    """
    transaction.on_commit(lambda: cache.delete(HIDDEN_HASHTAGS_KEY))


def _usable(key: str) -> str:
    key = hashtag_key(key or "")
    too_long = len(key) > FediHiddenHashtag._meta.get_field("key").max_length
    if not key or too_long or any(ch.isspace() for ch in key):
        return ""
    return key


def hide_hashtag(key: str) -> bool:
    """Take a hashtag's page off this server. Returns whether it was listed until now."""
    key = _usable(key)
    if not key:
        return False
    _, created = FediHiddenHashtag.objects.get_or_create(key=key)
    if created:
        forget_hidden_hashtags()
    return created


def show_hashtag(key: str) -> bool:
    """Put a hidden hashtag's page back. Returns whether it was hidden."""
    key = _usable(key)
    if not key:
        return False
    removed, _ = FediHiddenHashtag.objects.filter(key=key).delete()
    if removed:
        forget_hidden_hashtags()
    return bool(removed)
