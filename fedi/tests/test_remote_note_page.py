"""A peer's post has an address on this server, and it keeps working."""

import re
import uuid

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from fedi.models import FediRemoteActivity, FediRemoteActor

REMOTE_HOST = "peer.example"
REMOTE_ACTOR_ID = f"https://{REMOTE_HOST}/users/bob"


def note_payload(*, note_id, content, kind="Create", url=""):
    obj = {
        "id": note_id,
        "type": "Note",
        "content": content,
        "attributedTo": REMOTE_ACTOR_ID,
    }
    if url:
        obj["url"] = url
    return {
        "id": f"https://{REMOTE_HOST}/act/{uuid.uuid4()}",
        "type": kind,
        "actor": REMOTE_ACTOR_ID,
        "object": obj,
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class RemoteNotePageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.peer = FediRemoteActor.objects.create(
            id=REMOTE_ACTOR_ID,
            username="bob",
            display_name="Bob",
            host=REMOTE_HOST,
            is_moviebuff=True,
        )
        cls.note_id = f"https://{REMOTE_HOST}/notes/{uuid.uuid4()}"

    def store(self, *, content="hello from bob", kind="Create", url=""):
        payload = note_payload(note_id=self.note_id, content=content, kind=kind, url=url)
        return FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=payload["id"],
            type=kind,
            payload=payload,
        )

    def test_a_peers_post_is_readable_here(self):
        row = self.store()
        response = self.client.get(reverse("remote_note", args=[row.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "hello from bob")
        self.assertContains(response, "@bob@peer.example")

    def test_the_page_points_at_the_server_that_holds_the_original(self):
        row = self.store(url=f"https://{REMOTE_HOST}/@bob/1")
        response = self.client.get(reverse("remote_note", args=[row.id]))
        self.assertContains(response, f"https://{REMOTE_HOST}/@bob/1")
        # A copy does not claim to be the version worth indexing.
        self.assertContains(response, 'rel="canonical"')

    def test_the_conversation_is_said_to_be_partial_in_one_line_naming_its_server(self):
        row = self.store(url=f"https://{REMOTE_HOST}/@bob/1")
        response = self.client.get(reverse("remote_note", args=[row.id]))
        line = re.search(
            r'<p class="activity-thread-partial">\s*(.*?)\s*</p>', response.content.decode(), re.S
        )
        self.assertEqual(
            line.group(1),
            f'Partial conversation · <a href="https://{REMOTE_HOST}/@bob/1" '
            'rel="nofollow noopener noreferrer">'
            f'View on {REMOTE_HOST}<span aria-hidden="true"> &#x2197;&#xFE0E;</span></a>',
        )
        self.assertNotContains(response, "lives on its original server")

    def test_the_line_names_the_server_the_original_is_read_on_in_french(self):
        row = self.store(url=f"https://{REMOTE_HOST}/@bob/1")
        reader = get_user_model().objects.create_user("lea", password="pw-for-a-test")
        reader.userprofile.language = "fr"
        reader.userprofile.save()
        self.client.force_login(reader)
        response = self.client.get(reverse("remote_note", args=[row.id]))
        self.assertContains(
            response, f'Conversation partielle · <a href="https://{REMOTE_HOST}/@bob/1"'
        )
        self.assertContains(response, f"Voir sur {REMOTE_HOST}")

    def test_an_edit_does_not_break_the_address_minted_before_it(self):
        first = self.store(content="first go")
        self.store(content="second go", kind="Update")
        response = self.client.get(reverse("remote_note", args=[first.id]))
        self.assertContains(response, "second go")
        self.assertNotContains(response, "first go")

    def test_a_post_nobody_here_has_seen_is_not_invented(self):
        self.assertEqual(self.client.get(reverse("remote_note", args=[9999])).status_code, 404)

    def test_a_peers_page_sends_the_reader_here_and_not_off_the_site(self):
        row = self.store()
        response = self.client.get(reverse("remote_profile", args=[REMOTE_HOST, "bob"]))
        self.assertContains(response, reverse("remote_note", args=[row.id]))

    def test_the_menu_offers_both_places_a_peers_post_can_be_read(self):
        self.store(url=f"https://{REMOTE_HOST}/@bob/1")
        response = self.client.get(reverse("remote_profile", args=[REMOTE_HOST, "bob"]))
        self.assertContains(response, "Open on this server")
        self.assertContains(response, "Open the original post")
        # Said on the post's own page only, not under a card in a list.
        self.assertNotContains(response, "Partial conversation")
        # Somebody else's post is not ours to take down.
        self.assertNotContains(response, "Delete")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class NoteAddressTests(SimpleTestCase):
    def test_a_post_of_ours_is_at_home_under_its_own_id(self):
        from fedi.cards import note_addresses

        here = "https://example.com/notes/abc"
        self.assertEqual(
            note_addresses({"id": here}),
            {"note_id": here, "permalink": here, "origin_url": "", "origin_host": ""},
        )

    def test_a_peers_post_has_a_page_here_and_an_original_elsewhere(self):
        from fedi.cards import note_addresses

        there = "https://peer.example/notes/abc"
        self.assertEqual(
            note_addresses({"id": there, "url": "https://peer.example/@bob/1"}, "/posts/7"),
            {
                "note_id": there,
                "permalink": "/posts/7",
                "origin_url": "https://peer.example/@bob/1",
                "origin_host": "peer.example",
            },
        )

    def test_a_post_that_names_no_page_of_its_own_is_read_at_its_id(self):
        from fedi.cards import note_addresses

        there = "https://peer.example/notes/abc"
        self.assertEqual(note_addresses({"id": there})["origin_url"], there)
