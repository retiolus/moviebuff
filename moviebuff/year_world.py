"""Where a year's titles were made and what language they were made in.

A title counts once, a series however many of its episodes were seen, and a
co-production in each of its countries. The map is a grid of dots, one per
country it falls in: ``maps/world.json`` was sampled once from Natural Earth's
1:110m countries (public domain) every 2.25 degrees, a country too small for the
grid given one dot where it lies and one too small for those outlines placed by
hand, so drawing it reads no geometry at all.
"""

from __future__ import annotations

import functools
import json
from collections import Counter
from pathlib import Path

from moviebuff.countries import country_name
from moviebuff.facts import flag, language_name
from moviebuff.year_review import Year

COUNTRY_ROWS = 5
LANGUAGE_ROWS = 4
# The fewest titles a country holds to be drawn in each shade, palest first.
SHADES = (1, 5, 25, 100)
# TMDB's code for a title in no language at all, a silent film or a score.
NO_LANGUAGE = "xx"

# Countries TMDB still files old films under, drawn where their land is now.
ON_THE_MAP = {"SU": "RU", "YU": "RS", "CS": "RS", "XC": "CZ", "XG": "DE"}

_MAP = Path(__file__).with_name("maps") / "world.json"


@functools.cache
def _world() -> dict:
    return json.loads(_MAP.read_text(encoding="utf-8"))


def _titles(read: Year) -> list:
    shows = {show.pk: show for show, _ in read.episodes}.values()
    return [*(movie for movie, _ in read.films), *shows]


def _country(code: str, said: str) -> str:
    # The countries a reader can pick are named in their language; any other
    # keeps the name TMDB gave it rather than a bare code.
    named = str(country_name(code))
    return said if named == code and said else named


def _ranked(counted: Counter, names: dict) -> list[tuple[str, int]]:
    return sorted(counted.items(), key=lambda item: (-item[1], str(names[item[0]]).casefold()))


def _shade(count: int) -> int:
    return sum(count >= least for least in SHADES)


def dot_map(counted: Counter, names: dict) -> dict:
    """The world's dots, the countries the year holds drawn apart and shaded."""
    world = _world()
    drawn = {ON_THE_MAP.get(code, code) for code in counted}
    land = "".join(path for code, path in world["dots"].items() if code not in drawn)
    lit = [
        {
            "path": world["dots"][ON_THE_MAP.get(code, code)],
            "shade": _shade(count),
            "name": names[code],
            "count": count,
        }
        for code, count in counted.items()
        if ON_THE_MAP.get(code, code) in world["dots"]
    ]
    return {"width": world["width"], "height": world["height"], "land": land, "lit": lit}


def countries(read: Year) -> dict | None:
    """The countries the year's titles were made in, most first, with its map."""
    counted, names, placed, outside_us = Counter(), {}, 0, 0
    for title in _titles(read):
        codes = {
            entry["code"].upper(): entry.get("name") or ""
            for entry in title.production_countries or []
            if isinstance(entry, dict) and len(entry.get("code") or "") == 2
        }
        if not codes:
            continue
        placed += 1
        outside_us += "US" not in codes
        counted.update(codes.keys())
        for code, said in codes.items():
            names[code] = _country(code, said)
    if not counted:
        return None
    ranked = _ranked(counted, names)
    most = ranked[0][1]

    def row(code, count):
        return {"code": code, "name": names[code], "flag": flag(code), "count": count}

    several = len(ranked) > 1
    return {
        "count": len(ranked),
        "rows": [
            {**row(code, count), "width": round(100 * count / most, 1), "top": index == 0}
            for index, (code, count) in enumerate(ranked[:COUNTRY_ROWS])
        ],
        "rest": [row(code, count) for code, count in ranked[COUNTRY_ROWS:]],
        # How much of the year came from elsewhere than Hollywood says something
        # only when Hollywood is in it; otherwise, how much the first country weighs.
        "outside_us": round(100 * outside_us / placed) if several and "US" in counted else None,
        "first_share": round(100 * most / placed) if several and "US" not in counted else None,
        "map": dot_map(counted, names),
    }


def languages(read: Year) -> dict | None:
    """The languages the year's titles were made in, most first."""
    counted = Counter(
        title.original_language
        for title in _titles(read)
        if title.original_language and title.original_language != NO_LANGUAGE
    )
    if not counted:
        return None
    names = {code: language_name(code) for code in counted}
    ranked = _ranked(counted, names)
    most = ranked[0][1]
    return {
        "count": len(ranked),
        "rows": [
            {
                "name": names[code],
                "count": count,
                "width": round(100 * count / most, 1),
                "top": index == 0,
            }
            for index, (code, count) in enumerate(ranked[:LANGUAGE_ROWS])
        ],
        "rest": [names[code] for code, _count in ranked[LANGUAGE_ROWS:]],
    }
