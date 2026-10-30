"""An address a peer wrote is drawn as a link only if a browser opens it as a page."""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from fedi.models import (
    FediActivity,
    FediReply,
)
from fedi.services.replies import ingest_reply
from fedi.utils import written_by
from fedi.utils_remote import peer_link

MAL = "https://mal.example/users/mallory"

HOSTILE = (
    "javascript:alert(1)//",
    " JaVaScRiPt:alert(1)//",
    "\tjavascript:alert(1)//",
    "\x01\x1fjavascript:alert(1)//",
    "java\nscript:alert(1)//",
    "data:text/html,<script>alert(1)</script>",
    "DATA:image/svg+xml,<svg onload=alert(1)>",
    "vbscript:msgbox(1)",
    "javascript://mal.example/%0Aalert(1)",
)


class _Pages(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.member = get_user_model().objects.create_user("alice", password="pwd")
        self.signed_in = Client()
        self.signed_in.force_login(self.member)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class WrittenDownTests(_Pages):
    """What is kept from now on is checked as it is kept."""

    def test_an_answer_whose_id_is_no_address_is_refused(self):
        hostile = "javascript://mal.example/%0Aalert(1)"

        self.assertFalse(written_by(MAL, {"id": hostile, "attributedTo": MAL}))
        self.assertTrue(written_by(MAL, {"id": f"{MAL}/1", "attributedTo": MAL}))
        ours = "https://example.com/notes/1"
        FediActivity.objects.create(
            actor=self.member.fediactor,
            ap_id="https://example.com/activity/1",
            object_id=ours,
            type="Create",
            visibility="public",
            payload={"object": {"id": ours, "type": "Note"}},
        )
        answer = {"inReplyTo": ours, "attributedTo": MAL, "content": "<p>Hello</p>"}

        self.assertIsNone(ingest_reply({**answer, "id": hostile}, author={"id": MAL}))
        self.assertFalse(FediReply.objects.exists())
        self.assertIsNotNone(ingest_reply({**answer, "id": f"{MAL}/1"}, author={"id": MAL}))


class PeerLinkTests(TestCase):
    def test_refuses_whatever_is_not_a_web_address_with_a_host(self):
        for address in (
            *HOSTILE,
            "\x00javascript:alert(1)",
            " javascript:alert(1)",
            "https:javascript:alert(1)",
            "https:///no-host",
            "https://",
            "https://[not-an-ipv6/",
            "//mal.example/x",
            "/relative",
            "ftp://mal.example/x",
            "",
            None,
            7,
            ["https://mal.example/x"],
            {"href": "https://mal.example/x"},
        ):
            with self.subTest(address=address):
                self.assertEqual(peer_link(address), "")

    def test_keeps_a_web_address_as_it_was_written(self):
        for address in (
            "https://mal.example/x?y=1#z",
            "http://mal.example/x",
            "HTTPS://MAL.example/x",
            "https://[2001:db8::1]/x",
        ):
            with self.subTest(address=address):
                self.assertEqual(peer_link(address), address)
