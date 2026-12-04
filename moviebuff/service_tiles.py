"""The tiles a member picks a service from, one shape for every place the question is asked."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from django.contrib.staticfiles import finders


@lru_cache(maxsize=64)
def logo_of(key: str) -> str:
    """Return the static path of ``key``'s logo (``img/services/<key>.svg``), or ``""``."""
    path = f"img/services/{key}.svg"
    return path if finders.find(path) else ""


@dataclass(frozen=True)
class Tile:
    key: str
    name: str
    # What this member already has from it, in a few words, or nothing.
    line: str = ""
    # Heard from, for a service that reports as a member watches.
    linked: bool = False
    # Titles it sent that are waiting for the member to say what they are.
    waiting: int = 0
    # Where the tile leads, when not to the service's own page.
    href: str = ""

    @property
    def logo(self) -> str:
        return logo_of(self.key)
