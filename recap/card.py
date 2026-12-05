"""A recap drawn as one picture for link previews, with the font kept beside this module.

The renderer is handed every poster beforehand and fetches nothing.
"""

from __future__ import annotations

import base64
from functools import cache
from itertools import islice
from pathlib import Path
from urllib.parse import urlparse

import resvg_py
from django.conf import settings
from django.contrib.staticfiles import finders
from django.template.loader import render_to_string
from django.utils import translation
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from connectors.tmdb_images import poster
from moviebuff.catalogue_language import genre_name

FONTS = Path(__file__).resolve().parent / "fonts"
POSTERS = 6
WIDTH, HEIGHT = 1200, 630
# Inter's bold glyphs average about six tenths of their size across.
GLYPH = 0.6
# The room the server's name has on the card's top line, beside the date of a year still running.
HOST_ROOM = 446


def fit(text: str, width: float, size: float) -> int:
    """The largest font size up to ``size`` that keeps ``text`` within ``width``."""
    return int(min(size, width / (GLYPH * max(len(text), 1))))


def _width(text: str, size: float) -> float:
    """What ``text`` takes across at ``size``, with the gap after it; nothing for no text."""
    return GLYPH * len(text) * size + 24 if text else 0


@cache
def static_picture(path: str) -> str:
    """The SVG among the static files at ``path`` as a data address, or ``""``."""
    found = finders.find(path)
    if not found:
        return ""
    return f"data:image/svg+xml;base64,{base64.b64encode(Path(found).read_bytes()).decode()}"


def mark() -> str:
    """MovieBuff's logo, as drawn on a dark ground."""
    return static_picture("img/mark-on-dark.svg")


def server_host() -> str:
    """This server's address, printed where a picture shared on its own carries no link."""
    return urlparse(settings.ACTIVITYPUB_DOMAIN).hostname or ""


def poster_path(title) -> str:
    """The TMDB path of a film's or a series' poster, as the image host names it."""
    return getattr(title, "poster_path", "") or title.tmdb_poster_path or ""


def chosen_titles(page: dict) -> list:
    """The titles whose posters stand on the picture: the best graded first."""
    rows = page["best"] or page["best_by_others"]
    titles = [row["title"] for row in rows]
    titles += [movie for movie, _ in page["wall"]]
    titles += [drawn["row"].show for drawn in page["series"]["rows"]]
    picked, seen = [], set()
    for title in titles:
        key = (type(title).__name__, title.pk)
        if key not in seen and poster_path(title):
            seen.add(key)
            picked.append(title)
    return picked[:POSTERS]


class Posters:
    """Posters read once each, at each size asked, as data addresses an SVG can carry."""

    def __init__(self):
        self.read: dict[tuple[str, str], str] = {}

    def __call__(self, title, size: str = "w185") -> str:
        """The poster of ``title``, or ``""`` when it cannot be read."""
        key = (poster_path(title), size)
        if key not in self.read:
            found = poster(key[0], size) if key[0] else None
            self.read[key] = (
                f"data:{found[1]};base64,{base64.b64encode(found[0]).decode()}" if found else ""
            )
        return self.read[key]


def read_posters(titles, posters: Posters, most: int, size: str = "w185") -> list[str]:
    """The first ``most`` posters that could be read, asking no further."""
    return list(islice(filter(None, (posters(title, size) for title in titles)), most))


def figure_words(totals: dict) -> dict:
    """What the year's three figures are of, worded for their numbers."""
    return {
        "films": ngettext("movie", "movies", totals["films"]),
        "episodes": ngettext("episode", "episodes", totals["episodes"]),
        "hours": _("watched"),
    }


def as_of(page: dict) -> str:
    """The day a year still running was drawn on, worded; ``""`` for a year over."""
    return _("As of %(day)s") % {"day": date_format(page["until"], "j F")} if page["until"] else ""


def card_svg(owner, page: dict, images: list[str], language: str) -> str:
    """The picture as SVG, worded in ``language``.

    Worded here, not in the template: the message catalogue does not read SVG.
    """
    slots = [
        {"x": 696 + column * 156, "y": 84 + row * 246, "href": href}
        for (row, column), href in zip(
            [(r, c) for r in range(2) for c in range(3)], images, strict=False
        )
    ]
    totals = page["totals"]
    with translation.override(language):
        genre = next((genre_name(part["key"]) for part in page["genres"] if part["key"]), "")
        words = {
            "whose": _("The year of @%(name)s") % {"name": owner.username},
            "films_in": _("%(year)s in movies") % {"year": page["year"]},
            "series_in": _("and in series"),
            **figure_words(totals),
            "genre": _("Genre of the year: %(genre)s") % {"genre": genre} if genre else "",
            "as_of": as_of(page),
            "host": server_host(),
        }
        return render_to_string(
            "recap/card.svg",
            {
                "y": page,
                "slots": slots,
                "words": words,
                "wide": not slots,
                "behind": images[0] if images else "",
                "host_size": fit(words["host"], HOST_ROOM - _width(words["as_of"], 20), 28),
                "mark": mark(),
            },
        )


def render(svg: str, width: int = WIDTH, height: int = HEIGHT) -> bytes:
    return bytes(
        resvg_py.svg_to_bytes(
            svg_string=svg,
            skip_system_fonts=True,
            font_dirs=[str(FONTS)],
            font_family="Inter",
            sans_serif_family="Inter",
            width=width,
            height=height,
        )
    )
