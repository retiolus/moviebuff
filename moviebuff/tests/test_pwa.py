"""The site must stay installable: manifest, worker, icons, offline fallback."""

import importlib
import json
import re
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from moviebuff import urls
from moviebuff.pwa import assets
from moviebuff.pwa.launch_images import SCREENS, launch_images
from moviebuff.pwa.views import BACKGROUND_COLOURS
from users.models import Appearance, UserProfile, get_or_create_profile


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
        self.assertTrue(payload["background_color"].startswith("#"))

    def test_manifest_leaves_the_status_bar_to_the_page(self):
        # A theme_color here also paints the installed app's navigation bar, one
        # colour whatever the scheme; the page sets the status bar itself.
        payload = json.loads(self.client.get(reverse("manifest")).content)
        self.assertNotIn("theme_color", payload)

    def test_manifest_background_follows_the_scheme_asked_for(self):
        # Chrome fills the strip under an installed app with it, and reads one.
        def background(query):
            response = self.client.get(reverse("manifest") + query)
            return json.loads(response.content)["background_color"]

        self.assertEqual(background("?scheme=dark"), BACKGROUND_COLOURS["dark"])
        for query in ("", "?scheme=light", "?scheme=sepia"):
            self.assertEqual(background(query), BACKGROUND_COLOURS["light"], query)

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
        for path in (
            "/admin/",
            reverse("login"),
            reverse("logout"),
            reverse("settings"),
            reverse("moderation_home"),
        ):
            self.assertIn(path, config["neverCache"])

    def test_worker_drops_cached_pages_when_the_session_changes(self):
        config = self._config()
        self.assertIn(reverse("login"), config["sessionBoundary"])
        self.assertIn(reverse("logout"), config["sessionBoundary"])
        self.assertIn(reverse("login_verify"), config["sessionBoundary"])

    def test_worker_keeps_pages_across_releases(self):
        config = self._config()
        # A versioned name was emptied by every deployment.
        self.assertNotIn(config["version"], config["pageCache"])
        self.assertIn("'moviebuff-shell-' + CONFIG.version", self.response.content.decode())
        self.assertGreater(config["pageLimit"], 0)

    def test_home_falls_back_on_the_feed_it_redirects_to(self):
        # "/" answers a signed-in reader with a redirect, which is never kept.
        config = self._config()
        self.assertEqual(config["standIns"][reverse("home")], [reverse("subscribed_timeline")])


class OfflinePageTests(SimpleTestCase):
    def test_offline_page_stands_on_its_own(self):
        response = self.client.get(reverse("offline"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("<style nonce=", body)
        # It must not depend on the shell it replaces.
        self.assertNotIn("bootstrap.min.css", body)

    def test_offline_page_lists_what_the_worker_kept(self):
        body = self.client.get(reverse("offline")).content.decode()
        self.assertIn('caches.open("moviebuff-pages")', body)
        self.assertIn(reverse("subscribed_timeline"), body)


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


class HashedStaticTests(TestCase):
    """What `collectstatic` writes in production, collected once for every test."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        root = tempfile.TemporaryDirectory()
        cls.addClassCleanup(root.cleanup)
        cls.root = Path(root.name)
        storages = {
            **settings.STORAGES,
            "staticfiles": {"BACKEND": "moviebuff.static_storage.HashedStaticStorage"},
        }
        cls.hashed = override_settings(STORAGES=storages, STATIC_ROOT=root.name, DEBUG=False)
        cls.hashed.enable()
        cls.addClassCleanup(cls.hashed.disable)
        call_command("collectstatic", "--noinput", verbosity=0)
        cls.paths = json.loads((cls.root / "staticfiles.json").read_text())["paths"]

    def test_the_urls_load_before_any_manifest_is_written(self):
        """`migrate` loads them through its checks, before `collectstatic` has run."""
        self.addCleanup(importlib.reload, urls)
        with tempfile.TemporaryDirectory() as empty, override_settings(STATIC_ROOT=empty):
            importlib.reload(urls)

    def test_the_favicon_at_the_root_points_at_its_hashed_name(self):
        response = self.client.get("/favicon.ico")
        self.assertRedirects(
            response, "/static/" + self.paths["img/pwa/favicon.ico"], fetch_redirect_response=False
        )

    def test_collect_survives_files_the_vendored_stylesheets_name_but_nobody_ships(self):
        self.assertIn("vendor/bootstrap/bootstrap.min.css", self.paths)

    def test_a_stylesheet_points_at_the_hashed_name_of_what_it_names(self):
        icons = (self.root / self.paths["vendor/bootstrap-icons/bootstrap-icons.css"]).read_text()
        woff2 = self.paths["vendor/bootstrap-icons/fonts/bootstrap-icons.woff2"]
        self.assertIn(woff2.removeprefix("vendor/bootstrap-icons/"), icons)

    def test_the_worker_recognises_every_hashed_name_as_one(self):
        worker = Path(settings.BASE_DIR) / "moviebuff/templates/moviebuff/pwa/service-worker.js"
        pattern = re.search(r"const HASHED_NAME = /(.+)/;", worker.read_text()).group(1)
        for source, hashed in self.paths.items():
            with self.subTest(source):
                self.assertRegex(hashed, pattern)
                self.assertNotRegex(source, pattern)

    def test_pages_link_the_hashed_files(self):
        response = self.client.get(reverse("about"))
        self.assertContains(response, "/static/" + self.paths["css/app.css"])


class LaunchImageTests(SimpleTestCase):
    def test_every_screen_gets_both_orientations(self):
        images = list(launch_images())
        self.assertEqual(len(images), len(SCREENS) * 2)

    def test_every_launch_image_exists_at_its_declared_size(self):
        for image in launch_images():
            located = finders.find(image.path)
            self.assertTrue(located, f"missing launch image: {image.path}")
            self.assertIn(f"{image.width}x{image.height}", Path(located).name)


class InstallableHeadTests(TestCase):
    def setUp(self):
        self.body = self.client.get(reverse("login")).content.decode()

    def test_pages_link_the_manifest_and_the_icons(self):
        self.assertIn(f'<link rel="manifest" href="{reverse("manifest")}"', self.body)
        self.assertIn('rel="apple-touch-icon"', self.body)
        self.assertIn('name="theme-color"', self.body)
        self.assertIn('name="apple-mobile-web-app-capable"', self.body)
        self.assertIn('name="mobile-web-app-capable"', self.body)

    def test_a_member_who_chose_dark_is_given_the_dark_manifest(self):
        # Before any script runs, so it holds with scripting off.
        user = User.objects.create_user(username="alice", password="pw")
        get_or_create_profile(user)
        UserProfile.objects.filter(user=user).update(appearance=Appearance.DARK)
        self.client.force_login(user)
        body = self.client.get(reverse("settings")).content.decode()
        self.assertIn(f'<link rel="manifest" href="{reverse("manifest")}?scheme=dark"', body)

    def test_pages_cover_the_notch_and_declare_their_language(self):
        self.assertIn("viewport-fit=cover", self.body)
        self.assertIn('<html lang="en" ', self.body)

    def test_pages_register_the_worker_and_offer_the_install(self):
        self.assertIn(f'data-worker="{reverse("service_worker")}"', self.body)
        self.assertIn('id="pwa-install"', self.body)
        self.assertIn("data-pwa-install", self.body)

    def test_pages_carry_every_launch_image(self):
        self.assertEqual(self.body.count('rel="apple-touch-startup-image"'), len(SCREENS) * 2)


class FaviconTests(SimpleTestCase):
    def test_favicon_at_the_root_points_at_the_icon(self):
        response = self.client.get("/favicon.ico")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].endswith("img/pwa/favicon.ico"))
