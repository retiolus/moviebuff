"""A recap drawn as stories, 9:16 pictures to share one highlight each.

A word's width is only guessed, from Inter's average glyph.
"""

from __future__ import annotations

import logging
import re

from django.template.loader import render_to_string
from django.utils import translation
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from moviebuff.year_titles import stars

from .card import GLYPH, Posters, as_of, figure_words, fit, mark, read_posters, server_host
from .models import Moment

logger = logging.getLogger(__name__)

WIDTH, HEIGHT = 1080, 1920
MARGIN = 96
INNER = WIDTH - 2 * MARGIN
# What the mark and its gap take before the server's name, and the most that name may take.
MARK, HOST_ROOM = 70, 400
# What XML refuses to carry, which a title from TMDB may still hold.
UNWRITABLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
SUMMARY_COLUMNS, SUMMARY_ROWS = 8, 3
WALL_COLUMNS, WALL_ROWS = 8, 6
GENRES = 5
# Bars from the most to the least.
SHADES = ["#a5a1f8", "#8f8af2", "#7a74ef", "#655fe9", "#524be0", "#4f46e5"]


def wrap(text: str, width: float, size: float, most: int = 3) -> list[str]:
    """``text`` broken into lines that fit ``width``, the last cut short with an ellipsis."""
    room = max(int(width / (GLYPH * size)), 1)
    lines: list[str] = []
    for word in UNWRITABLE.sub("", text).split():
        if lines and len(lines[-1]) + 1 + len(word) <= room:
            lines[-1] += f" {word}"
        else:
            lines.append(word)
    if len(lines) > most:
        lines = lines[:most]
        lines[-1] = lines[-1][: room - 1].rstrip() + "…"
    return [line if len(line) <= room else line[: room - 1] + "…" for line in lines] or [""]


def slot(name: str, n: int, x: float, y: float, width: float, href: str, round_: int = 12) -> dict:
    """A poster's place: ``href`` drawn ``width`` across, at its own 2:3."""
    return {
        "id": f"{name}-{n}",
        "x": x,
        "y": y,
        "w": width,
        "h": width * 1.5,
        "r": round_,
        "href": href,
    }


def wall(hrefs: list[str], columns: int, top: float, gap: float) -> list[dict]:
    """Posters in rows of ``columns`` across the story, from ``top`` down."""
    side = (INNER - (columns - 1) * gap) / columns
    return [
        slot(
            "wall",
            n,
            MARGIN + (n % columns) * (side + gap),
            top + (n // columns) * (side * 1.5 + gap),
            side,
            href,
            8,
        )
        for n, href in enumerate(hrefs)
    ]


def heading(kicker: str, title: str, under: str = "") -> dict:
    return {
        "kicker": kicker.upper(),
        "title": title,
        "size": fit(title, INNER, 118),
        "under": under,
    }


def summary(page: dict, posters: Posters) -> dict:
    """The whole year on one story, for whoever shares only one."""
    titles = [movie for movie, _viewing in page["wall"]]
    titles += [drawn["row"].show for drawn in page["series"]["rows"]]
    hrefs = read_posters(titles, posters, SUMMARY_COLUMNS * SUMMARY_ROWS)
    tiles = wall(hrefs, SUMMARY_COLUMNS, 640, 10)
    below = tiles[-1]["y"] + tiles[-1]["h"] + 120 if tiles else 640
    totals = page["totals"]
    words = figure_words(totals)
    figures = [
        (_("%(hours)s h") % {"hours": totals[key]} if key == "hours" else totals[key], words[key])
        for key in ("films", "episodes", "hours")
        if totals[key]
    ]
    return {
        "kicker": _("My year in movies and series").upper(),
        "tiles": tiles,
        "figures": [
            {"x": MARGIN + n * INNER / len(figures), "value": value, "label": label}
            for n, (value, label) in enumerate(figures)
        ],
        "figures_y": below,
        "rule_y": below + 130,
        "facts": [
            {"x": MARGIN + n * INNER / 2, "label": label, "value": value, "size": size}
            for n, (label, value, size) in enumerate(_facts(page))
        ],
        "facts_y": below + 210,
        "behind": hrefs[0] if hrefs else "",
    }


def _facts(page: dict) -> list[tuple[str, str, int]]:
    """The year's top title and genre, each with the size that fits it in half the story."""
    facts = []
    if page["best"]:
        top = page["best"][0]
        label = _("Top movie") if top["kind"] == "movie" else _("Top series")
        facts.append((label, top["title"].display_title))
    genre = next((part["label"] for part in page["genres"] if part["key"]), "")
    if genre:
        facts.append((_("Top genre"), genre))
    room = INNER / 2 - 40
    sized = []
    for label, value in facts:
        size = max(fit(value, room, 44), 34)
        sized.append((label, wrap(value, room, size, most=1)[0], size))
    return sized


def movies(page: dict, posters: Posters) -> dict | None:
    count = page["totals"]["films"]
    room = WALL_COLUMNS * WALL_ROWS
    hrefs = read_posters((movie for movie, _viewing in page["wall"]), posters, room)
    if not hrefs:
        return None
    shown = hrefs[: room - 1] if count > room else hrefs
    title = ngettext("%(counter)s movie", "%(counter)s movies", count) % {"counter": count}
    return {
        **heading(_("Movies"), title),
        "tiles": wall([*shown, ""] if count > len(shown) else shown, WALL_COLUMNS, 600, 12),
        "more": count - len(shown),
        "behind": hrefs[0],
    }


def best(page: dict, posters: Posters) -> dict | None:
    rows = page["best"]
    if len(rows) < 3:
        return None
    first, *others = rows
    title = wrap(first["title"].display_title, INNER - 476, 52)
    side = (INNER - 3 * 24) / 4
    behind = posters(first["title"], "w500")
    return {
        **heading(_("Best rated"), _("My top %(count)s") % {"count": len(rows)}),
        "first": {**slot("best", 1, MARGIN, 610, 420, behind, 18), "stars": stars(first["mine"])},
        "lines": [{"y": 830 + n * 60, "text": line} for n, line in enumerate(title)],
        "stars_y": 830 + 60 * len(title) + 24,
        "others": [
            {
                **slot(
                    "best",
                    n + 2,
                    MARGIN + n * (side + 24),
                    1270,
                    side,
                    posters(row["title"], "w342"),
                ),
                "rank": n + 2,
                "badge": MARGIN + n * (side + 24) + 34,
            }
            for n, row in enumerate(others)
        ],
        "behind": behind,
    }


def genres(page: dict, posters: Posters) -> dict | None:
    parts = [part for part in page["genres"] if part["key"]][:GENRES]
    if not parts:
        return None
    top = parts[0]["count"]
    tiles = []
    if page["run"] > 1:
        days = ngettext("%(count)s day", "%(count)s days", page["run"]) % {"count": page["run"]}
        tiles.append((_("Longest run"), days))
    if page["weekday"]:
        tiles.append((_("Favourite day"), str(page["weekday"])))
    half = (INNER - 32) / 2
    return {
        **heading(_("Genres"), _("Mostly %(genre)s") % {"genre": parts[0]["label"]}),
        "bars": [
            {**part, "y": 650 + n * 116, "length": INNER * part["count"] / top, "shade": SHADES[n]}
            for n, part in enumerate(parts)
        ],
        "tiles": [
            {
                "x": MARGIN + n * (half + 32),
                "label": label,
                "value": value,
                "size": fit(value, half - 88, 58),
            }
            for n, (label, value) in enumerate(tiles)
        ],
        "half": half,
        "behind": "",
    }


def series(page: dict, posters: Posters) -> dict | None:
    rows = [drawn["row"] for drawn in page["series"]["rows"]]
    if not rows:
        return None
    totals = page["totals"]
    top = max(row.episodes for row in rows)
    track = INNER - 124
    return {
        **heading(
            _("Series"),
            ngettext("%(counter)s episode", "%(counter)s episodes", totals["episodes"])
            % {"counter": totals["episodes"]},
            ngettext("of %(count)s series", "of %(count)s series", totals["series"])
            % {"count": totals["series"]},
        ),
        "rows": [
            {
                **slot("series", n, MARGIN, 610 + n * 158, 92, posters(row.show), 8),
                "title": wrap(row.show.display_title, track - 100, 40, most=1)[0],
                "episodes": row.episodes,
                "length": track * row.episodes / top,
                "shade": SHADES[n],
            }
            for n, row in enumerate(rows)
        ],
        "track": track,
        "track_x": MARGIN + 124,
        "behind": posters(rows[0].show),
    }


DRAWN = {
    Moment.SUMMARY: summary,
    Moment.MOVIES: movies,
    Moment.BEST: best,
    Moment.GENRES: genres,
    Moment.SERIES: series,
}


def story_svgs(owner, page: dict, posters: Posters, language: str) -> list[tuple[str, str]]:
    """Each story the year has something for, in reading order, worded in ``language``.

    A story that cannot be laid out is left out, and the others drawn all the same.
    """
    drawn = []
    with translation.override(language):
        whose = " · ".join(filter(None, [f"@{owner.username}", str(page["year"]), as_of(page)]))
        host = server_host()
        size = fit(host, HOST_ROOM, 32)
        shared = {
            "y": page,
            "host": host,
            "host_size": size,
            "mark": mark(),
            "whose": whose,
            "whose_size": fit(whose, INNER - MARK - GLYPH * len(host) * size - 40, 30),
        }
        for moment, lay_out in DRAWN.items():
            try:
                laid = lay_out(page, posters)
                if laid is not None:
                    context = {**laid, **shared, "margin": MARGIN, "inner": INNER}
                    drawn.append((moment, render_to_string(f"recap/stories/{moment}.svg", context)))
            except Exception:
                logger.exception("recap.story.failed moment=%s", moment)
    return drawn
