"""An account elsewhere that keeps no shelves still has its words about titles here.

A Mastodon account's page here showed its profile and nothing else, although
this server held its answers in conversations about a film. It now shows what
the account said here about a film or a series — its posts naming one, and its
answers in threads that began from one — and nothing else it said.
"""

import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity, FediRemoteActivity, FediRemoteActor
from fedi.services.replies import ingest_reply

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
BOB = "https://mamot.example/users/bob"


def gladiator():
    return [{"type": "Movie", "name": "Gladiator (2000)", "href": "https://example.com/movies/1"}]


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AnyAccountAboutTitlesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bob = FediRemoteActor.objects.create(
            id=BOB, username="bob", display_name="Bob", host="mamot.example"
        )
        alice = get_user_model().objects.create_user("alice", password="pwd")
        profile = alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.alice = alice.fediactor
        cls.counter = 0

    def our_post(self, *, titled):
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        obj = {"id": note_id, "type": "Note", "content": "said here"}
        if titled:
            obj["tag"] = gladiator()
        FediActivity.objects.create(
            actor=self.alice,
            ap_id=f"https://example.com/activities/{uuid.uuid4()}",
            type="Create",
            payload={"type": "Create", "object": obj},
        )
        return note_id

    def bob_answers(self, note_id):
        self.counter += 1
        return ingest_reply(
            {
                "id": f"{BOB}/statuses/{self.counter}",
                "type": "Note",
                "attributedTo": BOB,
                "inReplyTo": note_id,
                "content": f"<p>answer {self.counter}</p>",
                "published": "2026-09-28T10:00:00Z",
                "to": [PUBLIC],
            },
            author={"id": BOB, "preferredUsername": "bob", "name": "Bob", "url": BOB},
        )

    def bob_posts(self, *, titled):
        self.counter += 1
        note_id = f"{BOB}/statuses/{self.counter}"
        obj = {"id": note_id, "type": "Note", "attributedTo": BOB, "content": "x", "to": [PUBLIC]}
        if titled:
            obj["tag"] = gladiator()
        FediRemoteActivity.objects.create(
            remote_actor=self.bob,
            ap_id=f"{note_id}/activity",
            type="Create",
            payload={"type": "Create", "actor": BOB, "object": obj},
        )
        return note_id

    def page(self, **params):
        return self.client.get(reverse("remote_profile", args=["mamot.example", "bob"]), params)

    @staticmethod
    def card(key):
        return f'data-item-key="{key}"'

    def test_an_answer_in_a_conversation_about_a_film_is_on_the_page(self):
        answer = self.bob_answers(self.our_post(titled=True))

        self.assertContains(self.page(), self.card(answer.ap_id))

    def test_an_answer_in_a_conversation_about_nothing_we_catalogue_is_not(self):
        answer = self.bob_answers(self.our_post(titled=False))

        self.assertNotContains(self.page(), self.card(answer.ap_id))

    def test_a_post_naming_a_film_is_on_the_page(self):
        note_id = self.bob_posts(titled=True)

        self.assertContains(self.page(), self.card(note_id))

    def test_a_post_about_anything_else_is_not(self):
        note_id = self.bob_posts(titled=False)

        self.assertNotContains(self.page(), self.card(note_id))

    def test_the_page_offers_no_shelves_for_an_account_that_keeps_none(self):
        self.bob_posts(titled=True)

        response = self.page(tab="watched")

        self.assertNotContains(response, 'href="?tab=watched"')
        self.assertEqual(response.status_code, 200)

    def test_it_says_what_it_shows_and_what_it_leaves_out(self):
        self.assertContains(self.page(), "about movies and series")
