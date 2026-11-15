"""A recap drawn as one picture, for the preview a link shows wherever it is pasted.

Drawn from an SVG template with the font kept beside this module, so it looks
the same on every server whatever fonts the system has, and from posters read
beforehand: the renderer is given everything it draws and fetches nothing.
"""

from __future__ import annotations

import base64
from pathlib import Path

import resvg_py
from django.template.loader import render_to_string
from django.utils import translation
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from connectors.tmdb_images import poster
from moviebuff.catalogue_language import genre_name

FONTS = Path(__file__).resolve().parent / "fonts"
POSTERS = 6
WIDTH, HEIGHT = 1200, 630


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


def read_posters(titles) -> list[str]:
    """Each poster that could be read, as a data address the SVG can carry."""
    images = []
    for title in titles:
        found = poster(poster_path(title))
        if found:
            body, kind = found
            images.append(f"data:{kind};base64,{base64.b64encode(body).decode()}")
    return images


def card_svg(owner, page: dict, images: list[str], language: str) -> str:
    """The picture as SVG, worded in ``language``.

    The words are put together here rather than in the template, which the
    message catalogue does not read.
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
            "films_in": _("%(year)s in films") % {"year": page["year"]},
            "series_in": _("and in series"),
            "films": ngettext("film", "films", totals["films"]),
            "episodes": ngettext("episode", "episodes", totals["episodes"]),
            "hours": _("watched"),
            "genre": _("Genre of the year: %(genre)s") % {"genre": genre} if genre else "",
        }
        return render_to_string(
            "recap/card.svg", {"y": page, "slots": slots, "words": words, "wide": not slots}
        )


def render(svg: str) -> bytes:
    return resvg_py.svg_to_bytes(
        svg_string=svg,
        skip_system_fonts=True,
        font_dirs=[str(FONTS)],
        font_family="Inter",
        sans_serif_family="Inter",
        width=WIDTH,
        height=HEIGHT,
    )
