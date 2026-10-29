from __future__ import annotations

import hashlib
import json
import ssl
from datetime import UTC, datetime
from pathlib import Path
from urllib.request import urlopen

import certifi
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

# Use the environment's trusted certificates and append certifi's bundle so that
# corporate/self-signed CAs provided via SSL_CERT_FILE are still honored while
# also including the standard root certificates from certifi.
TLS_CONTEXT = ssl.create_default_context()
TLS_CONTEXT.load_verify_locations(cafile=certifi.where())

# Seconds a CDN may take to answer one file before the upgrade step gives up.
DOWNLOAD_TIMEOUT = 30


class Command(BaseCommand):
    """Download frontend assets like Bootstrap and Bootstrap Icons."""

    help = "Fetch and cache frontend assets"

    def handle(self, *args, **options):
        # AUTO_FETCH_ASSETS governs the fetch runserver makes on its own
        # (manage.py). Asked for by name, the command always does its job: an
        # upgrade step that printed a line and fetched nothing would leave the
        # site unstyled with nothing to say why.
        vendor_dir = Path(settings.STATIC_VENDOR_DIR)
        vendor_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = vendor_dir / ".assets.json"

        manifest_versions = {}
        if manifest_path.exists():
            try:
                manifest_versions = json.loads(manifest_path.read_text())["versions"]
            except (OSError, ValueError, KeyError, TypeError) as unreadable:
                # Only a record of what was fetched last: without it every file
                # is fetched again, which costs a download and nothing else.
                self.stderr.write(f"Ignoring unreadable {manifest_path}: {unreadable!r}")

        required_versions = {
            "bootstrap": settings.BOOTSTRAP_VERSION,
            "bootstrap_icons": settings.BOOTSTRAP_ICONS_VERSION,
            "htmx": settings.HTMX_VERSION,
        }

        if manifest_versions == required_versions and self._assets_exist(vendor_dir):
            self.stdout.write(self.style.SUCCESS("Frontend assets are up to date"))
            return

        for name, asset in settings.FRONTEND_ASSETS.items():
            self._download_asset(vendor_dir, name, asset)

        manifest = {
            "versions": required_versions,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        manifest_path.write_text(json.dumps(manifest))
        self.stdout.write(self.style.SUCCESS("Frontend assets fetched"))

    def _assets_exist(self, vendor_dir: Path) -> bool:
        for asset in settings.FRONTEND_ASSETS.values():
            path = vendor_dir / asset["path"]
            if not path.exists() or self._sha256(path) != asset["sha256"]:
                return False
        return True

    def _download_asset(self, vendor_dir: Path, name: str, asset: dict) -> None:
        path = vendor_dir / asset["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        self.stdout.write(f"Downloading {name} from {asset['url']}")
        try:
            with urlopen(asset["url"], context=TLS_CONTEXT, timeout=DOWNLOAD_TIMEOUT) as resp:  # nosec: B310 - remote url is trusted
                data = resp.read()
        except OSError as failed:
            raise CommandError(
                f"Could not download {name} from {asset['url']}: {failed}"
            ) from failed
        checksum = hashlib.sha256(data).hexdigest()
        if checksum != asset["sha256"]:
            raise CommandError(f"Checksum mismatch for {name}")
        path.write_bytes(data)

    def _sha256(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()
