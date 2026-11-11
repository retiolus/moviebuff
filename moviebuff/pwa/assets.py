"""The files the installed app ships with, and the version stamp they share."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.templatetags.static import static

from moviebuff.version import running_version


@dataclass(frozen=True)
class Icon:
    """One entry of the manifest's icon list."""

    path: str
    size: int
    purpose: str = "any"

    @property
    def url(self) -> str:
        return static(self.path)

    @property
    def sizes(self) -> str:
        return f"{self.size}x{self.size}"


ICONS = (
    Icon("img/pwa/icon-192.png", 192),
    Icon("img/pwa/icon-256.png", 256),
    Icon("img/pwa/icon-384.png", 384),
    Icon("img/pwa/icon-512.png", 512),
    Icon("img/pwa/icon-maskable-192.png", 192, "maskable"),
    Icon("img/pwa/icon-maskable-512.png", 512, "maskable"),
)

SHORTCUT_ICON = ICONS[0]
APPLE_TOUCH_ICON = Icon("img/pwa/apple-touch-icon.png", 180)
FAVICONS = (Icon("img/pwa/favicon-32.png", 32), Icon("img/pwa/favicon-16.png", 16))
VECTOR_ICON = "img/pwa/icon.svg"
FAVICON_ICO = "img/pwa/favicon.ico"

# Screenshots widen the Android install dialog into a proper app listing. They
# are captures of the running site, so they only appear once they exist.
SCREENSHOTS = (
    ("img/pwa/screenshot-narrow.jpg", 824, 1830, "narrow"),
    ("img/pwa/screenshot-wide.jpg", 2560, 1600, "wide"),
)

# Kept in the cache from the moment the worker installs, so a cold start with no
# network still renders. Anything missing at install time is simply skipped.
PRECACHED_STATIC = (
    "css/themes/moviebuff.css",
    "css/bootstrap-bridge.css",
    "css/app.css",
    "css/pwa.css",
    "js/pwa.js",
    "js/infinite_scroll.js",
    "img/pwa/icon.svg",
    "img/pwa/icon-192.png",
    "img/mark-on-light.svg",
    "img/mark-on-dark.svg",
    "vendor/bootstrap/bootstrap.min.css",
    "vendor/bootstrap/bootstrap.bundle.min.js",
    "vendor/bootstrap-icons/bootstrap-icons.css",
    "vendor/bootstrap-icons/fonts/bootstrap-icons.woff2",
    "vendor/htmx/htmx.min.js",
)

_version_cache: str | None = None


def _fingerprint(path: str) -> str:
    """Return a change-detecting stamp for one static file, or '' if absent."""
    located = finders.find(path)
    if not located:
        return ""
    stat = Path(located).stat()
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def asset_version() -> str:
    """Return a stamp that changes whenever a shipped asset changes.

    The service worker embeds it in its cache names, which is what makes a
    deployment reach browsers that already hold the previous release.
    """
    global _version_cache
    if _version_cache is not None and not settings.DEBUG:
        return _version_cache
    digest = hashlib.sha256()
    release = str(running_version())
    digest.update(release.encode())
    for path in PRECACHED_STATIC:
        digest.update(f"{path}={_fingerprint(path)}\n".encode())
    version = f"{release}-{digest.hexdigest()[:12]}"
    _version_cache = version
    return version


def precached_urls() -> list[str]:
    """Return the URLs of the shipped static files that actually exist."""
    return [static(path) for path in PRECACHED_STATIC if finders.find(path)]
