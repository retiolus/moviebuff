"""The tiles a member picks a service from, wherever the question is asked.

Two Settings tabs ask it today — where a history comes from, where a member
watches — and the page a new member lands on after signing up will ask it next.
One shape for all of them, filled by whichever app knows the state: a tile says
which service, and what this member already has from it.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from django.contrib.staticfiles import finders


@lru_cache(maxsize=64)
def logo_of(key: str) -> str:
    """Return the static path of ``key``'s logo, or ``""`` when there is none.

    Found by the key — ``img/services/<key>.svg`` — so a service added later is a
    file dropped beside the others, not a field filled twice. A service without
    one, or a connection whose kind is no longer known, is drawn with its initial.
    """
    path = f"img/services/{key}.svg"
    return path if finders.find(path) else ""


@dataclass(frozen=True)
class Tile:
    """One service, as the grid draws it."""

    key: str
    name: str
    # What this member already has from it, in a few words, or nothing.
    line: str = ""
    # Heard from, for a service that reports as a member watches.
    linked: bool = False
    # Titles it sent that are waiting for the member to say what they are.
    waiting: int = 0

    @property
    def logo(self) -> str:
        return logo_of(self.key)
