"""Endpoints an installed web app needs: manifest, service worker, offline page."""

from __future__ import annotations

import json

from django.conf import settings
from django.contrib.staticfiles import finders
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.utils.translation import get_language
from django.utils.translation import gettext as _

from moviebuff.navigation import SHORTCUT_ITEMS
from moviebuff.pwa.assets import (
    APPLE_TOUCH_ICON,
    FAVICON_ICO,
    ICONS,
    SCREENSHOTS,
    SHORTCUT_ICON,
    asset_version,
    precached_urls,
)

APP_NAME = "MovieBuff"

# The status bar colour a page starts with, before its own script reads the
# theme back (see base.html). Not in the manifest, where it would also paint the
# navigation bar of the installed app, one colour whatever the scheme.
THEME_COLOUR = "#ffffff"
# The launch screen, and the strip under the page: from Android 15 Chrome leaves
# the navigation bar of an installed app transparent over a window filled with
# the manifest's background_color. Chrome reads one, with no dark variant, so the
# page links the manifest of its own scheme. The tab bar's --mb-surface in
# css/themes/moviebuff.css, which the strip sits right under.
BACKGROUND_COLOURS = {"light": "#ffffff", "dark": "#161925"}

# Hosts serving the posters and avatars worth keeping between visits.
REMOTE_IMAGE_HOSTS = ("image.tmdb.org", "gravatar.com", "secure.gravatar.com")
REMOTE_IMAGE_LIMIT = 120
# Hashed static files kept across releases: a page holds about thirty, so several releases' worth.
STATIC_LIMIT = 200

# Pages kept for reading offline. Not tied to the release, so a deployment does
# not take them away; signing in or out still does. The offline page reads the
# same cache to list them, hence one name for both.
PAGE_CACHE = "moviebuff-pages"
PAGE_LIMIT = 80

# How long a page with a copy kept waits on the network before showing the copy.
NETWORK_PATIENCE_MS = 5000

# What a system notification is drawn beside. The app's own icon, because that
# is what a reader recognises in a tray of them.
NOTIFICATION_ICON = "img/pwa/icon-192.png"


def _shortcuts() -> list[dict]:
    """Return the long-press menu of the installed icon.

    Read from the same list the bar is drawn from. Written out separately, it
    drifted without anyone noticing: it went on offering a timeline the bar had
    replaced, and never learnt about the one that replaced it.
    """
    # A launcher shortcut is drawn small: the 192 pixel icon is all it needs.
    icon = [{"src": SHORTCUT_ICON.url, "sizes": SHORTCUT_ICON.sizes, "type": "image/png"}]
    shortcuts = [
        {
            "name": item["name"],
            "short_name": item["short_name"],
            "url": reverse(item["url_name"]),
            "icons": icon,
        }
        for item in SHORTCUT_ITEMS
    ]
    # Searching is a thing to do rather than a place to be, so it has no entry
    # in the bar — but it is the fastest of these from a cold start.
    shortcuts.append(
        {
            "name": _("Search for a movie or series"),
            "short_name": _("Search"),
            "url": reverse("search"),
            "icons": icon,
        }
    )
    return shortcuts


def _screenshots() -> list[dict]:
    return [
        {
            "src": static(path),
            "sizes": f"{width}x{height}",
            "type": "image/jpeg",
            "form_factor": form_factor,
            "label": _("The timeline of movies logged on this server"),
        }
        for path, width, height, form_factor in SCREENSHOTS
        if finders.find(path)
    ]


def build_manifest(*, scheme: str = "light") -> dict:
    """Return the web app manifest for a colour scheme, as a plain dictionary."""
    return {
        "id": "/",
        "name": APP_NAME,
        "short_name": APP_NAME,
        "description": _(
            "Log the movies you watch, rate them, review them, and follow movie "
            "lovers anywhere on the Fediverse."
        ),
        "lang": get_language() or settings.LANGUAGE_CODE,
        "dir": "ltr",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "display_override": ["standalone", "minimal-ui", "browser"],
        "orientation": "any",
        "background_color": BACKGROUND_COLOURS.get(scheme, BACKGROUND_COLOURS["light"]),
        "categories": ["social", "entertainment", "lifestyle"],
        "icons": [
            {
                "src": icon.url,
                "sizes": icon.sizes,
                "type": "image/png",
                "purpose": icon.purpose,
            }
            for icon in (*ICONS, APPLE_TOUCH_ICON)
        ],
        "screenshots": _screenshots(),
        "shortcuts": _shortcuts(),
    }


def manifest(request):
    """Serve the web app manifest, light unless ``?scheme=dark`` asks otherwise."""
    response = JsonResponse(
        build_manifest(scheme=request.GET.get("scheme", "light")),
        content_type="application/manifest+json",
    )
    response["Cache-Control"] = "public, max-age=600"
    patch_vary_headers(response, ("Accept-Language",))
    return response


def _stand_ins() -> dict[str, list[str]]:
    return {reverse("home"): [reverse("subscribed_timeline")]}


def service_worker(request):
    """Serve the service worker from the root, so it can control the whole site."""
    config = {
        "version": asset_version(),
        "offlineUrl": reverse("offline"),
        "precache": precached_urls(),
        "staticPrefix": settings.STATIC_URL,
        # Pages that are private, machine-readable or meaningless once stale.
        "neverCache": [
            "/admin/",
            reverse("login"),
            reverse("logout"),
            reverse("register"),
            reverse("settings"),
            reverse("password_change"),
            reverse("moderation_home"),
            "/.well-known/",
            "/nodeinfo/",
            "/inbox",
            "/stream",
        ],
        # Crossing one of these empties the page cache: what it holds belonged to
        # the session that just ended, or to nobody yet.
        "sessionBoundary": [reverse("login"), reverse("login_verify"), reverse("logout")],
        # A page that never lands in the cache under its own address, and what
        # to show in its place. "/" only ever answers a signed-in reader with a
        # redirect to the feed.
        "standIns": _stand_ins(),
        "pageCache": PAGE_CACHE,
        "pageLimit": PAGE_LIMIT,
        "networkPatience": NETWORK_PATIENCE_MS,
        "imageHosts": list(REMOTE_IMAGE_HOSTS),
        "imageLimit": REMOTE_IMAGE_LIMIT,
        "staticLimit": STATIC_LIMIT,
        # Where a notification the worker draws leads when nothing else says.
        "notificationsUrl": reverse("notifications"),
        "notificationIcon": static(NOTIFICATION_ICON),
    }
    response = render(
        request,
        "moviebuff/pwa/service-worker.js",
        {"config": json.dumps(config, sort_keys=True)},
        content_type="text/javascript; charset=utf-8",
    )
    # The browser re-fetches the worker on its own schedule; let it see changes.
    response["Cache-Control"] = "no-cache"
    response["Service-Worker-Allowed"] = "/"
    return response


def offline(request):
    """Render the page the service worker falls back to with no network."""
    home = reverse("home")
    return render(
        request,
        "moviebuff/pwa/offline.html",
        {
            "page_cache_json": json.dumps(PAGE_CACHE),
            "home_url": home,
            "home_candidates": json.dumps([home, *_stand_ins()[home]]),
        },
    )


def favicon(request):
    """Send a browser asking the root for its icon to the file, named only once it is asked."""
    return redirect(static(FAVICON_ICO))
