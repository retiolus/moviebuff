"""The kinds of sensitive titles MovieBuff tells apart, and how a server or a member treats each."""

from __future__ import annotations

from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy


class Category(models.TextChoices):
    # TMDB's own ``adult`` flag; the others are keywords TMDB files titles under.
    PORNOGRAPHY = "pornography", _("Pornography")
    EROTICA = "erotica", _("Erotica")
    HENTAI = "hentai", _("Hentai")
    ECCHI = "ecchi", _("Ecchi")


class Treatment(models.TextChoices):
    HIDDEN = "hidden", pgettext_lazy("sensitive title", "Hidden")
    WARNING = "warning", pgettext_lazy("sensitive title", "Content warning")
    SHOWN = "shown", pgettext_lazy("sensitive title", "Shown")


# What a server does with each kind until its moderators choose.
DEFAULTS = {
    Category.PORNOGRAPHY: Treatment.HIDDEN,
    Category.EROTICA: Treatment.WARNING,
    Category.HENTAI: Treatment.HIDDEN,
    Category.ECCHI: Treatment.WARNING,
}

KEYWORDS = {
    Category.EROTICA: frozenset({"softcore", "erotica", "erotic movie", "sexploitation"}),
    Category.HENTAI: frozenset({"hentai"}),
    Category.ECCHI: frozenset({"ecchi"}),
}

# The strictest of a title's kinds decides how it is treated.
STRICTNESS = (Treatment.SHOWN, Treatment.WARNING, Treatment.HIDDEN)


def categories_in(data) -> list[str] | None:
    """The kinds a TMDB answer files a title under; ``None`` when it says nothing of them.

    An answer without keywords (a search hit) speaks only for the flag, and only when it is raised.
    """
    keywords = data.get("keywords")
    found = [Category.PORNOGRAPHY.value] if data.get("adult") else []
    if keywords is None:
        return found or None
    # A film's keywords come as {"keywords": [...]}, a series' as {"results": [...]}.
    entries = keywords.get("keywords") or keywords.get("results") or []
    named = {str(entry.get("name") or "").casefold() for entry in entries}
    return found + [kind.value for kind, words in KEYWORDS.items() if not named.isdisjoint(words)]


def strictest(treatments) -> str:
    """The strictest of some treatments, ``shown`` for none."""
    return max(treatments, key=STRICTNESS.index, default=Treatment.SHOWN)


def without_kinds(rows, kinds, paths=("movie",), *, unless=None):
    """``rows`` without those whose title, reached by one of ``paths`` (``""``: the row itself), is
    of one of ``kinds``; ``unless`` is a ``Q`` of rows kept all the same.
    """
    for path in paths:
        field = f"{path}__sensitive_categories" if path else "sensitive_categories"
        kept_back = Q(**{f"{field}__has_any_keys": list(kinds)})
        rows = rows.exclude(kept_back if unless is None else kept_back & ~unless)
    return rows
