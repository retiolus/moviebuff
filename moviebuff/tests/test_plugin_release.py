"""The address a Jellyfin administrator adds once, and what it is allowed to hand out.

A name that matches no pattern is a 404, not a read; the manifest names whichever host answered.
"""

import json
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, override_settings

A_MANIFEST = [
    {
        "guid": "49fa2047-d3d7-4882-a397-8d415329a9ed",
        "name": "MovieBuff",
        "versions": [
            {
                "version": "1.0.0.0",
                "targetAbi": "10.11.0.0",
                "sourceUrl": "https://somewhere.example/jellyfin/MovieBuff_1.0.0.0.zip",
                "checksum": "0" * 32,
            }
        ],
    }
]


@override_settings(ALLOWED_HOSTS=["moviebuff.example", "testserver"])
class ManifestTests(SimpleTestCase):
    def setUp(self):
        # A real directory: what is pinned is which paths can be reached out of it.
        self.where = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(JELLYFIN_PLUGIN_DIR=self.where))

    def held(self, text):
        (self.where / "manifest.json").write_text(text, encoding="utf-8")

    def test_the_download_address_names_whichever_server_answered(self):
        self.held(json.dumps(A_MANIFEST))

        answer = self.client.get("/jellyfin/manifest.json", HTTP_HOST="moviebuff.example")

        given = json.loads(answer.content)
        self.assertEqual(
            given[0]["versions"][0]["sourceUrl"],
            "http://moviebuff.example/jellyfin/MovieBuff_1.0.0.0.zip",
        )

    def test_everything_else_in_the_document_is_left_exactly_as_it_was(self):
        # A rewritten checksum would make the plugin uninstallable; the guid is what a server files
        # settings under.
        self.held(json.dumps(A_MANIFEST))

        given = json.loads(self.client.get("/jellyfin/manifest.json").content)

        self.assertEqual(given[0]["guid"], A_MANIFEST[0]["guid"])
        self.assertEqual(given[0]["versions"][0]["checksum"], "0" * 32)
        self.assertEqual(given[0]["versions"][0]["targetAbi"], "10.11.0.0")

    def test_a_server_where_the_plugin_was_never_built_says_so_plainly(self):
        # Nothing to install on a machine that has not built it: an honest answer, not an error
        # about a directory.
        self.assertEqual(self.client.get("/jellyfin/manifest.json").status_code, 404)

    def test_a_document_that_cannot_be_read_is_not_half_served(self):
        self.held("{ this is not json")

        self.assertEqual(self.client.get("/jellyfin/manifest.json").status_code, 404)


@override_settings(ALLOWED_HOSTS=["moviebuff.example", "testserver"])
class ArchiveTests(SimpleTestCase):
    """One directory, one pattern, and nothing else reachable through either."""

    def setUp(self):
        self.where = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(JELLYFIN_PLUGIN_DIR=self.where))
        (self.where / "MovieBuff_1.0.0.0.zip").write_bytes(b"PK\x03\x04 not really")
        (self.where / "manifest.json").write_text("[]", encoding="utf-8")
        # Something beside them that must stay out of reach.
        (self.where / "secrets.env").write_text("KEY=hunter2", encoding="utf-8")

    def test_a_built_archive_is_served_as_one(self):
        answer = self.client.get("/jellyfin/MovieBuff_1.0.0.0.zip")

        self.assertEqual(answer.status_code, 200)
        self.assertEqual(answer["Content-Type"], "application/zip")

    def test_only_a_built_archive_is_served(self):
        for name in (
            "../../manage.py",
            "../../env/.env.dev",
            "MovieBuff_1.0.0.0.zip.bak",
            "manifest.json.zip",
            "secrets.env",
            "evil.zip",
        ):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(f"/jellyfin/{name}").status_code, 404)

    def test_a_name_that_matches_but_was_never_built_is_a_404_too(self):
        # The pattern says what may be asked for, not what exists.
        self.assertEqual(self.client.get("/jellyfin/MovieBuff_9.9.9.9.zip").status_code, 404)
