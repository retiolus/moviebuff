"""iOS launch images per screen size and orientation; without them Safari shows a blank page."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

# (CSS width, CSS height, device pixel ratio) in portrait, oldest first.
SCREENS: tuple[tuple[int, int, int], ...] = (
    (320, 568, 2),  # iPhone SE (1st generation)
    (375, 667, 2),  # iPhone SE (2nd and 3rd generation), 6/7/8
    (414, 736, 3),  # iPhone 8 Plus
    (375, 812, 3),  # iPhone X, XS, 11 Pro, 12 mini, 13 mini
    (414, 896, 2),  # iPhone XR, 11
    (414, 896, 3),  # iPhone XS Max, 11 Pro Max
    (390, 844, 3),  # iPhone 12, 13, 14
    (428, 926, 3),  # iPhone 12/13 Pro Max, 14 Plus
    (393, 852, 3),  # iPhone 14 Pro, 15, 15 Pro, 16
    (430, 932, 3),  # iPhone 14 Pro Max, 15 Plus, 15 Pro Max, 16 Plus
    (402, 874, 3),  # iPhone 16 Pro
    (440, 956, 3),  # iPhone 16 Pro Max
    (768, 1024, 2),  # iPad 9.7"
    (810, 1080, 2),  # iPad 10.2"
    (820, 1180, 2),  # iPad Air 10.9"
    (834, 1112, 2),  # iPad Pro 10.5"
    (834, 1194, 2),  # iPad Pro 11"
    (1024, 1366, 2),  # iPad Pro 12.9"
)


@dataclass(frozen=True)
class LaunchImage:
    width: int
    height: int
    media: str

    @property
    def name(self) -> str:
        return f"apple-splash-{self.width}x{self.height}.png"

    @property
    def path(self) -> str:
        return f"img/pwa/splash/{self.name}"


def launch_images() -> Iterator[LaunchImage]:
    for css_width, css_height, ratio in SCREENS:
        common = (
            f"(device-width: {css_width}px) and (device-height: {css_height}px) "
            f"and (-webkit-device-pixel-ratio: {ratio})"
        )
        yield LaunchImage(
            width=css_width * ratio,
            height=css_height * ratio,
            media=f"{common} and (orientation: portrait)",
        )
        yield LaunchImage(
            width=css_height * ratio,
            height=css_width * ratio,
            media=f"{common} and (orientation: landscape)",
        )
