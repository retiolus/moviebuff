"""Serve the Jellyfin plugin repository: a manifest and the zip it names.

Manifest addresses are rewritten to the host that answered; ``404`` where the plugin was not built.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from django.conf import settings
from django.http import FileResponse, Http404, JsonResponse
from django.templatetags.static import static

logger = logging.getLogger(__name__)

# The only filename shape served from that directory: an allowlist of one pattern, else a path to
# the disk.
ARCHIVE = re.compile(r"^MovieBuff_[0-9]+(?:\.[0-9]+){0,3}\.zip$")


def _held() -> Path:
    return Path(settings.JELLYFIN_PLUGIN_DIR)


def _read_manifest() -> list | None:
    """The repository document as built, or None where there is none to serve.

    Shared by the manifest and the panel offering its address, which must never offer a 404.
    """
    where = _held() / "manifest.json"
    try:
        held = json.loads(where.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        # Built but unreadable: the operator's to fix, no reason to fail a page.
        logger.warning("Plugin manifest %s cannot be read", where, exc_info=True)
        return None
    return held if isinstance(held, list) else None


def published() -> bool:
    return _read_manifest() is not None


def manifest(request):
    held = _read_manifest()
    if held is None:
        raise Http404
    icon = request.build_absolute_uri(static("img/pwa/icon-192.png"))
    for plugin in held:
        if not isinstance(plugin, dict):
            continue
        # Written here like the download addresses: a catalogue card with no picture gets scrolled
        # past.
        plugin["imageUrl"] = icon
        for version in plugin.get("versions", []):
            said = str(version.get("sourceUrl", ""))
            version["sourceUrl"] = request.build_absolute_uri(f"./{said.rsplit('/', 1)[-1]}")
    # Served as a list, which Jellyfin reads: the bare-array guard has to be waived.
    return JsonResponse(held, safe=False)


def archive(request, name):
    if not ARCHIVE.match(name):
        raise Http404
    where = _held() / name
    if not where.is_file():
        raise Http404
    return FileResponse(where.open("rb"), content_type="application/zip")
