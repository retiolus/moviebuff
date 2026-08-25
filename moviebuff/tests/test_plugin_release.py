"""The address a Jellyfin administrator adds once, and what it is allowed to hand out.

A plugin repository is two files and no session: a manifest anybody may read and
an archive anybody may download. That is by design — a media server fetching one
has no account here and never will — so what stands in for authorisation is that
there is nothing on the other end worth taking. Which makes the only real
question what else could be reached through it, and that is what most of this
file weighs. Everything served comes from one directory, named from one pattern,
and a name that does not match it is a 404 rather than a read.

The other half is the rewriting. One archive has to be installable from a
staging server and from production without being built twice, so the addresses
in the manifest name whichever host answered rather than whichever host the
packaging script was told about. A manifest that handed out the other server's
download address would work by accident today and fail the day the two hold
different versions.
"""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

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
        # A real directory rather than a mocked one: what is being pinned is
        # which paths can be reached out of it, and a mock would answer for a
        # filesystem that is not the one this runs against.
        self.where = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("moviebuff.plugin_release.DIST", self.where))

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
        # A checksum this rewrote would be a plugin nobody could install, and the
        # guid is what a server files the settings under.
        self.held(json.dumps(A_MANIFEST))

        given = json.loads(self.client.get("/jellyfin/manifest.json").content)

        self.assertEqual(given[0]["guid"], A_MANIFEST[0]["guid"])
        self.assertEqual(given[0]["versions"][0]["checksum"], "0" * 32)
        self.assertEqual(given[0]["versions"][0]["targetAbi"], "10.11.0.0")

    def test_a_server_where_the_plugin_was_never_built_says_so_plainly(self):
        # Honest rather than broken: there is genuinely nothing to install on a
        # machine that has not built it, and an error page about a missing
        # directory would tell an administrator to fix the wrong thing.
        self.assertEqual(self.client.get("/jellyfin/manifest.json").status_code, 404)

    def test_a_document_that_cannot_be_read_is_not_half_served(self):
        self.held("{ this is not json")

        self.assertEqual(self.client.get("/jellyfin/manifest.json").status_code, 404)


@override_settings(ALLOWED_HOSTS=["moviebuff.example", "testserver"])
class ArchiveTests(SimpleTestCase):
    """One directory, one pattern, and nothing else reachable through either."""

    def setUp(self):
        self.where = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("moviebuff.plugin_release.DIST", self.where))
        (self.where / "MovieBuff_1.0.0.0.zip").write_bytes(b"PK\x03\x04 not really")
        (self.where / "manifest.json").write_text("[]", encoding="utf-8")
        # Something beside them that must stay out of reach whatever is asked for.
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
