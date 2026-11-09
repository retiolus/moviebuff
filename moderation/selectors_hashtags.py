"""What the hashtags page reads: the hashtags hidden, and the ones in use lately."""

from collections import Counter

from django.core.cache import cache

from fedi.models import FediActivity, FediHiddenHashtag, FediRemoteActivity

# How many of the latest rows of each table are read, and how many hashtags are kept.
SCANNED = 5000
KEPT = 100
SHOWN = 40
CACHED_FOR = 600
HIDDEN_SHOWN = 500
CACHE_KEY = "moderation:hashtags:lately"


def hidden_hashtags():
    return FediHiddenHashtag.objects.order_by("key")[:HIDDEN_SHOWN]


def _counted() -> list[tuple[str, int]]:
    counts: Counter[str] = Counter()
    for model in (FediActivity, FediRemoteActivity):
        rows = model.objects.exclude(hashtags="").order_by("-pk").values_list("hashtags", flat=True)
        for framed in rows[:SCANNED]:
            counts.update(framed.split())
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:KEPT]


def used_lately() -> list[tuple[str, int]]:
    """The hashtags the latest posts declare most, here and elsewhere, hidden ones left out.

    Read over the latest rows only and kept ten minutes: it tells a moderator what
    is going around, not how often it was ever used.
    """
    counted = cache.get(CACHE_KEY)
    if counted is None:
        counted = _counted()
        cache.set(CACHE_KEY, counted, CACHED_FOR)
    hidden = set(FediHiddenHashtag.objects.values_list("key", flat=True))
    return [(key, count) for key, count in counted if key not in hidden][:SHOWN]
