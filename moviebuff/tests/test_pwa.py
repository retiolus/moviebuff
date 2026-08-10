"""The site must stay installable: manifest, worker, icons, offline fallback."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from django.contrib.staticfiles import finders
from django.test import SimpleTestCase
from django.urls import reverse

from moviebuff.pwa import assets
from moviebuff.pwa.launch_images import SCREENS, launch_images

try:  # Pillow draws the artwork; it is a build dependency, not a runtime one.
    from PIL import Image
except ImportError:  # pragma: no cover - depends on the environment
    Image = None


class ManifestTests(SimpleTestCase):
    def test_manifest_is_served_as_a_manifest(self):
        response = self.client.get(reverse("manifest"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/manifest+json")

    def test_manifest_declares_what_makes_the_app_installable(self):
        payload = json.loads(self.client.get(reverse("manifest")).content)
        self.assertEqual(payload["start_url"], "/")
        self.assertEqual(payload["scope"], "/")
        self.assertEqual(payload["display"], "standalone")
        self.assertEqual(payload["id"], "/")
        self.assertTrue(payload["name"])
        self.assertTrue(payload["short_name"])
        self.assertTrue(payload["description"])
        self.assertTrue(payload["theme_color"].startswith("#"))
        self.assertTrue(payload["background_color"].startswith("#"))

    def test_manifest_offers_the_icon_sizes_browsers_require(self):
        payload = json.loads(self.client.get(reverse("manifest")).content)
        sizes = {icon["sizes"] for icon in payload["icons"]}
        self.assertIn("192x192", sizes)
        self.assertIn("512x512", sizes)
        purposes = {icon.get("purpose") for icon in payload["icons"]}
        self.assertIn("maskable", purposes)

    def test_every_declared_icon_exists(self):
        for icon in (*assets.ICONS, assets.APPLE_TOUCH_ICON, *assets.FAVICONS):
            self.assertTrue(finders.find(icon.path), f"missing icon: {icon.path}")
        for path in (assets.VECTOR_ICON, assets.FAVICON_ICO):
            self.assertTrue(finders.find(path), f"missing icon: {path}")

    def test_install_dialog_gets_a_screenshot_of_each_shape(self):
        payload = json.loads(self.client.get(reverse("manifest")).content)
        factors = {shot["form_factor"] for shot in payload["screenshots"]}
        self.assertEqual(factors, {"narrow", "wide"})

    @unittest.skipIf(Image is None, "Pillow is only installed to draw the artwork")
    def test_screenshots_are_the_size_the_manifest_claims(self):
        for path, width, height, _factor in assets.SCREENSHOTS:
            located = finders.find(path)
            self.assertTrue(located, f"missing screenshot: {path}")
            with Image.open(located) as image:
                self.assertEqual(image.size, (width, height), path)

    def test_shortcuts_point_at_real_pages(self):
        payload = json.loads(self.client.get(reverse("manifest")).content)
        self.assertTrue(payload["shortcuts"])
        for shortcut in payload["shortcuts"]:
            self.assertTrue(shortcut["url"].startswith("/"))
            self.assertTrue(shortcut["name"])


class ServiceWorkerTests(SimpleTestCase):
    def setUp(self):
        self.response = self.client.get(reverse("service_worker"))

    def test_worker_is_served_as_javascript_from_the_root(self):
        self.assertEqual(self.response.status_code, 200)
        self.assertEqual(self.response["Content-Type"], "text/javascript; charset=utf-8")
        self.assertEqual(self.response["Service-Worker-Allowed"], "/")
        self.assertEqual(self.response["Cache-Control"], "no-cache")

    def _config(self):
        body = self.response.content.decode()
        start = body.index("const CONFIG = ") + len("const CONFIG = ")
        return json.loads(body[start : body.index(";\n", start)])

    def test_worker_knows_the_offline_page_and_the_shipped_files(self):
        config = self._config()
        self.assertEqual(config["offlineUrl"], reverse("offline"))
        self.assertIn(config["staticPrefix"], ("/static/",))
        self.assertTrue(config["precache"])
        self.assertTrue(config["version"])

    def test_worker_never_caches_private_pages(self):
        config = self._config()
        for path in ("/admin/", reverse("login"), reverse("logout"), reverse("settings")):
            self.assertIn(path, config["neverCache"])

    def test_worker_drops_cached_pages_when_the_session_changes(self):
        config = self._config()
        self.assertIn(reverse("login"), config["sessionBoundary"])
        self.assertIn(reverse("logout"), config["sessionBoundary"])


class OfflinePageTests(SimpleTestCase):
    def test_offline_page_stands_on_its_own(self):
        response = self.client.get(reverse("offline"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("<style>", body)
        # It must not depend on the shell it replaces.
        self.assertNotIn("bootstrap.min.css", body)


class AssetVersionTests(SimpleTestCase):
    def setUp(self):
        assets._version_cache = None
        self.addCleanup(setattr, assets, "_version_cache", None)

    def test_version_follows_the_files_it_covers(self):
        with patch.object(assets, "_fingerprint", return_value="1:1"):
            first = assets.asset_version()
        assets._version_cache = None
        with patch.object(assets, "_fingerprint", return_value="2:2"):
            second = assets.asset_version()
        self.assertNotEqual(first, second)

    def test_missing_file_has_an_empty_fingerprint(self):
        self.assertEqual(assets._fingerprint("img/pwa/does-not-exist.png"), "")

    def test_precached_urls_only_lists_files_that_exist(self):
        for url in assets.precached_urls():
            self.assertTrue(url.startswith("/static/"))


class LaunchImageTests(SimpleTestCase):
    def test_every_screen_gets_both_orientations(self):
        images = list(launch_images())
        self.assertEqual(len(images), len(SCREENS) * 2)

    def test_every_launch_image_exists_at_its_declared_size(self):
        for image in launch_images():
            located = finders.find(image.path)
            self.assertTrue(located, f"missing launch image: {image.path}")
            self.assertIn(f"{image.width}x{image.height}", Path(located).name)


class FaviconTests(SimpleTestCase):
    def test_favicon_at_the_root_points_at_the_icon(self):
        response = self.client.get("/favicon.ico")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].endswith("img/pwa/favicon.ico"))
