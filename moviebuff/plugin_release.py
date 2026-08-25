"""Serve the plugin the way a Jellyfin administrator expects to install one.

Nobody installs a Jellyfin plugin by putting a file somewhere. They add a
repository address, their server reads a manifest from it, picks the highest
version whose ABI it can load, downloads the archive and checks it against a
sum. So what has to be reachable is two things — a small JSON document and the
zip it names — and this is the least infrastructure that makes both true.

The addresses in the manifest are rewritten to whichever host answered, rather
than served as they were written at build time. That is what lets one archive be
installed from a staging server and from production without being rebuilt for
each, and what stops a manifest fetched from one of them handing out a download
address on the other — which would work by accident today and fail silently the
day the two hold different versions.

What is served is a build artefact and it is deliberately not in the repository:
a compiled assembly does not belong in git. So this answers ``404`` wherever the
plugin has not been built, which is honest — there is genuinely nothing to
install there — and never an error page about a missing directory.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from django.conf import settings
from django.http import FileResponse, Http404, JsonResponse
from django.templatetags.static import static

# Where the packaging script leaves its work. Named from the project root rather
# than from this file's own place, so moving this module does not quietly break
# the release.
DIST = Path(settings.BASE_DIR) / "jellyfin-plugin" / "dist"

# The only shape of name that will be served out of that directory. Not a
# convenience: everything else here is a filename arriving from outside, and an
# allowlist of one pattern is the whole of what keeps this from being a way to
# read the rest of the disk.
ARCHIVE = re.compile(r"^MovieBuff_[0-9]+(?:\.[0-9]+){0,3}\.zip$")


def manifest(request):
    """Return the repository document, with its download addresses pointed here."""
    where = DIST / "manifest.json"
    if not where.is_file():
        raise Http404
    try:
        held = json.loads(where.read_text(encoding="utf-8"))
    except ValueError as unreadable:
        raise Http404 from unreadable
    if not isinstance(held, list):
        raise Http404
    icon = request.build_absolute_uri(static("img/pwa/icon-192.png"))
    for plugin in held:
        if not isinstance(plugin, dict):
            continue
        # Written here rather than at build time for the same reason the download
        # addresses are, and it is not decoration: a catalogue draws every plugin
        # as a card with a picture on it, and the one with no picture is the one
        # an administrator scrolls past.
        plugin["imageUrl"] = icon
        for version in plugin.get("versions", []):
            said = str(version.get("sourceUrl", ""))
            version["sourceUrl"] = request.build_absolute_uri(f"./{said.rsplit('/', 1)[-1]}")
    # Served as a list, which is what a Jellyfin reads, so the usual guard
    # against handing a bare array to a browser has to be waived here.
    return JsonResponse(held, safe=False)


def archive(request, name):
    """Return one built archive, and nothing else that happens to be beside it."""
    if not ARCHIVE.match(name):
        raise Http404
    where = DIST / name
    if not where.is_file():
        raise Http404
    return FileResponse(where.open("rb"), content_type="application/zip")
