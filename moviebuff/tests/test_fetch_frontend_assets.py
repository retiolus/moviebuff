"""The command that puts Bootstrap and htmx where the pages look for them.

What it downloads is pinned by checksum in settings, so the tests hand it a
download of their own and a directory of their own: the real vendor directory
is what the running pages read.
"""

import hashlib
import io
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from moviebuff.management.commands.fetch_frontend_assets import DOWNLOAD_TIMEOUT

BODY = b"/* not really bootstrap */"


def _assets(body=BODY):
    return {
        "bootstrap_css": {
            "url": "https://cdn.example/bootstrap.min.css",
            "path": "bootstrap/bootstrap.min.css",
            "sha256": hashlib.sha256(body).hexdigest(),
        }
    }


class FetchFrontendAssetsTests(SimpleTestCase):
    def setUp(self):
        self.vendor = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.download = self.enterContext(
            patch(
                "moviebuff.management.commands.fetch_frontend_assets.urlopen",
                side_effect=lambda *args, **kwargs: io.BytesIO(BODY),
            )
        )

    def _fetch(self, **overrides):
        with override_settings(
            STATIC_VENDOR_DIR=self.vendor, FRONTEND_ASSETS=_assets(), **overrides
        ):
            call_command("fetch_frontend_assets", stdout=io.StringIO())

    def test_asked_for_by_name_it_fetches_even_where_runserver_may_not(self):
        # AUTO_FETCH_ASSETS=False is what the production sample sets, and the
        # upgrade steps run this command under it.
        self._fetch(AUTO_FETCH_ASSETS=False)

        self.assertEqual((self.vendor / "bootstrap/bootstrap.min.css").read_bytes(), BODY)

    def test_files_already_in_place_are_not_downloaded_again(self):
        self._fetch()
        self.download.reset_mock()

        self._fetch()

        self.download.assert_not_called()

    def test_a_download_that_does_not_match_its_checksum_is_refused(self):
        with (
            override_settings(STATIC_VENDOR_DIR=self.vendor, FRONTEND_ASSETS=_assets(b"other")),
            self.assertRaisesMessage(CommandError, "Checksum mismatch"),
        ):
            call_command("fetch_frontend_assets", stdout=io.StringIO())

        self.assertFalse((self.vendor / "bootstrap/bootstrap.min.css").exists())

    def test_no_download_may_hang_the_upgrade_step(self):
        self._fetch()

        self.assertEqual(self.download.call_args.kwargs["timeout"], DOWNLOAD_TIMEOUT)

    def test_a_download_that_fails_names_what_could_not_be_fetched(self):
        self.download.side_effect = TimeoutError("timed out")

        with self.assertRaisesMessage(CommandError, "bootstrap_css"):
            self._fetch()

    def test_an_unreadable_record_of_the_last_fetch_is_said_and_fetched_over(self):
        (self.vendor / ".assets.json").write_text("{ not json", encoding="utf-8")
        said = io.StringIO()

        with override_settings(STATIC_VENDOR_DIR=self.vendor, FRONTEND_ASSETS=_assets()):
            call_command("fetch_frontend_assets", stdout=io.StringIO(), stderr=said)

        self.assertIn(".assets.json", said.getvalue())
        self.assertEqual((self.vendor / "bootstrap/bootstrap.min.css").read_bytes(), BODY)
