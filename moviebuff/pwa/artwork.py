"""The MovieBuff mark, described once and rendered to SVG and PNG.

Home screen icons must exist as rasters at a dozen sizes, as an opaque square for
iOS, as a full-bleed variant for Android's mask and as a vector for browser tabs.
Keeping the geometry here — rather than in a drawing file — is what stops those
variants from drifting apart: every output below is generated from the same
coordinates, expressed as fractions of a unit square.

Rendering to PNG needs Pillow, which is a build dependency, not a runtime one:
the images it produces are committed. Only `manage.py generate_pwa_icons` imports
the raster half of this module.
"""

from __future__ import annotations

# Ink of the brand: a near-black screen and the amber of a lit film frame.
BACKDROP = "#12151e"
FILM = "#f4b740"
SPLASH_BACKGROUND = "#ffffff"

# Corner radius of the tile, as a fraction of its side, for the variants that
# carry their own rounding (browsers and iOS mask the rest themselves).
TILE_RADIUS = 0.22

# How much of the tile the mark occupies, per variant. The maskable value keeps
# the whole mark inside the 80%-diameter safe circle Android is free to crop to.
MARK_SCALE_TILE = 0.80
MARK_SCALE_MASKABLE = 0.70
MARK_SCALE_APPLE = 0.74
MARK_SCALE_FAVICON = 0.88

_PERFORATION = 0.06
_PERFORATION_RADIUS = 0.02
_PERFORATION_COLUMNS = (0.245, 0.755)
_PERFORATION_ROWS = (0.185, 0.30, 0.415, 0.585, 0.70, 0.815)


def mark_shapes() -> list[tuple]:
    """Return the mark as primitives in a unit square, back to front."""
    half = _PERFORATION / 2
    shapes: list[tuple] = [
        ("rect", FILM, 0.19, 0.10, 0.81, 0.90, 0.075),
    ]
    for cx in _PERFORATION_COLUMNS:
        for cy in _PERFORATION_ROWS:
            shapes.append(
                ("rect", BACKDROP, cx - half, cy - half, cx + half, cy + half, _PERFORATION_RADIUS)
            )
    shapes.append(("circle", BACKDROP, 0.5, 0.5, 0.145))
    shapes.append(("polygon", FILM, [(0.450, 0.425), (0.450, 0.575), (0.578, 0.500)]))
    return shapes


def _place(value: float, scale: float) -> float:
    """Map a unit coordinate into a tile where the mark covers ``scale``."""
    return 0.5 + (value - 0.5) * scale


def render_svg(
    *,
    mark_scale: float = MARK_SCALE_TILE,
    radius: float = TILE_RADIUS,
    background: str = BACKDROP,
    title: str = "MovieBuff",
) -> str:
    """Return the mark as a standalone SVG document on a square tile."""
    side = 100.0
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" '
        f'width="100" height="100" role="img" aria-label="{title}">',
        f"<title>{title}</title>",
        f'<rect width="100" height="100" rx="{radius * side:g}" ry="{radius * side:g}" '
        f'fill="{background}"/>',
    ]
    for shape in mark_shapes():
        kind, colour = shape[0], shape[1]
        if kind == "rect":
            x0, y0, x1, y1, corner = shape[2:]
            x0, x1 = _place(x0, mark_scale), _place(x1, mark_scale)
            y0, y1 = _place(y0, mark_scale), _place(y1, mark_scale)
            parts.append(
                f'<rect x="{x0 * side:g}" y="{y0 * side:g}" width="{(x1 - x0) * side:g}" '
                f'height="{(y1 - y0) * side:g}" rx="{corner * mark_scale * side:g}" '
                f'fill="{colour}"/>'
            )
        elif kind == "circle":
            cx, cy, r = shape[2:]
            parts.append(
                f'<circle cx="{_place(cx, mark_scale) * side:g}" '
                f'cy="{_place(cy, mark_scale) * side:g}" '
                f'r="{r * mark_scale * side:g}" fill="{colour}"/>'
            )
        else:
            points = " ".join(
                f"{_place(x, mark_scale) * side:g},{_place(y, mark_scale) * side:g}"
                for x, y in shape[2]
            )
            parts.append(f'<polygon points="{points}" fill="{colour}"/>')
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def render_tile(
    size: int,
    *,
    mark_scale: float = MARK_SCALE_TILE,
    radius: float = TILE_RADIUS,
    background: str = BACKDROP,
):
    """Return a square opaque icon of ``size`` pixels as a Pillow image."""
    from PIL import Image, ImageDraw

    supersample = 4
    canvas = size * supersample
    image = Image.new("RGB", (canvas, canvas), SPLASH_BACKGROUND)
    draw = ImageDraw.Draw(image)
    if radius:
        draw.rounded_rectangle(
            (0, 0, canvas - 1, canvas - 1), radius=radius * canvas, fill=background
        )
    else:
        draw.rectangle((0, 0, canvas - 1, canvas - 1), fill=background)

    for shape in mark_shapes():
        kind, colour = shape[0], shape[1]
        if kind == "rect":
            x0, y0, x1, y1, corner = shape[2:]
            draw.rounded_rectangle(
                (
                    _place(x0, mark_scale) * canvas,
                    _place(y0, mark_scale) * canvas,
                    _place(x1, mark_scale) * canvas,
                    _place(y1, mark_scale) * canvas,
                ),
                radius=corner * mark_scale * canvas,
                fill=colour,
            )
        elif kind == "circle":
            cx, cy, r = shape[2:]
            draw.ellipse(
                (
                    (_place(cx, mark_scale) - r * mark_scale) * canvas,
                    (_place(cy, mark_scale) - r * mark_scale) * canvas,
                    (_place(cx, mark_scale) + r * mark_scale) * canvas,
                    (_place(cy, mark_scale) + r * mark_scale) * canvas,
                ),
                fill=colour,
            )
        else:
            draw.polygon(
                [
                    (_place(x, mark_scale) * canvas, _place(y, mark_scale) * canvas)
                    for x, y in shape[2]
                ],
                fill=colour,
            )

    return image.resize((size, size), Image.LANCZOS)


def render_splash(width: int, height: int):
    """Return an iOS launch image: the tile centred on the app background."""
    from PIL import Image

    image = Image.new("RGB", (width, height), SPLASH_BACKGROUND)
    tile_size = max(64, int(min(width, height) * 0.28))
    tile = render_tile(tile_size)
    image.paste(tile, ((width - tile_size) // 2, (height - tile_size) // 2))
    # Two flat colours and one small tile: a palette costs a tenth of the bytes.
    return image.convert("P", palette=Image.ADAPTIVE, colors=64)
