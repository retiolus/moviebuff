"""An account or a post on another server, opened here to follow or answer it."""

import uuid
from unittest.mock import patch
from urllib.parse import quote

from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.answers import writer_of
from fedi.models import FediRemoteActivity, FediRemoteActor
from fedi.services.blocks import block
from fedi.services.remote_sync import record_remote_activity
from notifications.tests.harness import a_member
from users.models import Restriction
from users.services_restrictions import restrict

PEER = "https://peer.example"
NOTE = f"{PEER}/users/bob/statuses/1"
BOB = {
    "id": f"{PEER}/users/bob",
    "type": "Person",
    "preferredUsername": "bob",
    "inbox": f"{PEER}/users/bob/inbox",
}


def a_note(note_id=NOTE):
    return {
        "id": note_id,
        "type": "Note",
        "attributedTo": BOB["id"],
        "content": "<p>Still the best paranoia movie.</p>",
        "to": ["https://www.w3.org/ns/activitystreams#Public"],
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AuthorizeInteractionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")

    def setUp(self):
        self.client.force_login(self.alice)

    def open(self, uri, *, served=None, refetched=None):
        """Ask this server to open ``uri``; ``served`` is what is read at that address."""
        with (
            patch("fedi.services.links.fetch_ap_object", return_value=served) as fetched,
            patch("fedi.answers.fetch_ap_object", return_value=refetched) as fetched_again,
            patch("fedi.answers.fetch_actor", return_value=BOB),
            patch("fedi.tasks._queue"),
        ):
            response = self.client.get(reverse("authorize_interaction"), {"uri": uri})
        self.fetched = [
            call.args[0] for call in fetched.call_args_list + fetched_again.call_args_list
        ]
        return response

    def test_a_visitor_signs_in_first_and_comes_back(self):
        self.client.logout()

        response = self.open("acct:bob@peer.example")

        address = (
            f"{reverse('authorize_interaction')}?uri={quote('acct:bob@peer.example', safe='')}"
        )
        self.assertRedirects(
            response,
            f"{reverse('login')}?next={quote(address, safe='')}",
            fetch_redirect_response=False,
        )

    def test_an_account_is_opened_on_its_page_here(self):
        for uri, page in (
            ("acct:bob@peer.example", "/remote/peer.example/bob"),
            ("@bob@Peer.Example", "/remote/peer.example/bob"),
            ("acct:ALICE@example.com", "/users/alice"),
        ):
            with self.subTest(uri):
                self.assertRedirects(self.open(uri), page, fetch_redirect_response=False)

    def test_a_suspended_member_is_not_confirmed(self):
        restrict(a_member("carol"), restriction=Restriction.SUSPENDED)

        self.assertContains(self.open("acct:Carol@example.com"), "Nothing here answers that link")

    def test_a_post_read_from_its_server_is_kept_and_opened_for_the_member_alone(self):
        response = self.open(NOTE, served=a_note())

        row = FediRemoteActivity.objects.get(object_id=NOTE)
        self.assertRedirects(
            response, reverse("remote_note", args=[row.id]), fetch_redirect_response=False
        )
        self.assertEqual(self.fetched, [NOTE])
        # A stranger's word reaches no timeline, title or hashtag page.
        self.assertEqual((row.listed, row.about_a_title, row.hashtags), (False, False, ""))
        with patch("fedi.tasks._queue"):
            self.assertContains(self.client.get(response.url), "best paranoia movie")

    def test_a_post_held_and_kept_from_the_member_is_left_as_it_was(self):
        with patch("fedi.answers.fetch_actor", return_value=BOB):
            writer_of(BOB["id"])
        record_remote_activity(BOB["id"], a_note(), chase_answers=False)
        block(self.alice.fediactor, BOB["id"])

        response = self.open(NOTE, served=a_note())

        self.assertContains(response, "Nothing here answers that link")
        self.assertTrue(FediRemoteActivity.objects.get(object_id=NOTE).listed)

    def test_a_post_found_at_its_page_is_read_again_at_its_own_address(self):
        page = f"{PEER}/@bob/1"

        response = self.open(page, served=a_note(), refetched=a_note())

        row = FediRemoteActivity.objects.get(object_id=NOTE)
        self.assertRedirects(
            response, reverse("remote_note", args=[row.id]), fetch_redirect_response=False
        )
        self.assertEqual(self.fetched, [page, NOTE])

    def test_a_post_another_server_claims_or_one_of_ours_is_not_kept(self):
        ours = f"https://example.com/notes/{uuid.uuid4()}"
        for uri, claimed in (
            (f"{PEER}/@bob/1", "https://elsewhere.example/notes/1"),
            (NOTE, "https://www.peer.example/users/bob/statuses/1"),
            (ours, ours),
        ):
            with self.subTest(uri):
                note = a_note(claimed)
                # Each written by an account on the server it claims.
                note["attributedTo"] = {
                    ours: self.alice.fediactor.actor_id,
                    NOTE.replace("peer", "www.peer"): f"https://www.{PEER[8:]}/users/bob",
                }.get(claimed, BOB["id"])
                response = self.open(uri, served=note, refetched=note)

                self.assertContains(response, "Nothing here answers that link")
                self.assertFalse(FediRemoteActivity.objects.exists())
                self.assertFalse(FediRemoteActor.objects.exists())

    def test_what_names_nothing_is_said_so(self):
        self.assertContains(self.open(f"{PEER}/nothing"), "Nothing here answers that link")
        self.assertContains(self.open("https://peer.example:port/x"), "Nothing here answers")
        self.assertEqual(self.open("not an address").status_code, 404)
        self.assertFalse(FediRemoteActor.objects.exists())

    def test_webfinger_names_this_address_to_follow_from_here(self):
        finger = self.client.get(reverse("webfinger"), {"resource": "acct:alice@example.com"})

        links = {link["rel"]: link for link in finger.json()["links"]}
        self.assertEqual(
            links["http://ostatus.org/schema/1.0/subscribe"]["template"],
            "https://example.com/authorize_interaction?uri={uri}",
        )
