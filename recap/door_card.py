"""The picture a link to the recap before signing up shows: the offer, nobody's year."""

from __future__ import annotations

from django.core.cache import cache
from django.template.loader import render_to_string
from django.utils import translation
from django.utils.translation import gettext as _

from moviebuff.version import running_version

from .card import GLYPH, HOST_ROOM, fit, mark, render, server_host, static_picture
from .stories import wrap

# Drawn once a day per year and language: anybody may ask for it, unchallenged.
KEPT_FOR = 24 * 3600
# Logos in rows of three, then two, centred in the panel at the right.
LOGO_SIDE, LOGO_GAP, LOGOS_PER_ROW = 120, 28, 3
PANEL_X, PANEL_Y, PANEL_WIDTH, PANEL_HEIGHT = 696, 48, 456, 534


def _grid(hrefs: list[str]) -> list[dict]:
    rows = [hrefs[n : n + LOGOS_PER_ROW] for n in range(0, len(hrefs), LOGOS_PER_ROW)]
    top = PANEL_Y + (PANEL_HEIGHT - len(rows) * (LOGO_SIDE + LOGO_GAP) + LOGO_GAP) / 2
    placed = []
    for r, row in enumerate(rows):
        left = PANEL_X + (PANEL_WIDTH - len(row) * (LOGO_SIDE + LOGO_GAP) + LOGO_GAP) / 2
        placed += [
            {
                "x": left + n * (LOGO_SIDE + LOGO_GAP),
                "y": top + r * (LOGO_SIDE + LOGO_GAP),
                "href": href,
            }
            for n, href in enumerate(row)
        ]
    return placed


def door_card_svg(year: int, logos: list[str], language: str) -> str:
    """The picture as SVG, worded in ``language``, with the services' ``logos`` (static paths)."""
    hrefs = [href for href in map(static_picture, logos) if href]
    with translation.override(language):
        host = server_host()
        said = _("Bring your history and see your recap, no account needed.")
        button = _("See my recap")
        return render_to_string(
            "recap/door_card.svg",
            {
                "host": host,
                "mark": mark(),
                "host_size": fit(host, HOST_ROOM, 28),
                "kicker": _("Your recap"),
                "films_in": _("%(year)s in movies") % {"year": year},
                "series_in": _("and in series"),
                # Regular glyphs, narrower than the bold ones ``wrap`` counts, fill the 504 across.
                "said": [
                    {"y": 400 + n * 36, "text": line}
                    for n, line in enumerate(wrap(said, 600, 26, most=2))
                ],
                "button": button,
                "button_width": (width := GLYPH * len(button) * 22 + 56),
                "button_middle": 96 + width / 2,
                "logos": _grid(hrefs),
                "side": LOGO_SIDE,
            },
        )


def door_card(year: int, logos: list[str], language: str) -> bytes:
    """The picture as PNG, drawn again only once a day or with new code."""
    key = f"recap.door_card.{running_version()}.{year}.{language}.{server_host()}"
    png = cache.get(key)
    if png is None:
        png = render(door_card_svg(year, logos, language))
        cache.set(key, png, KEPT_FOR)
    return png
