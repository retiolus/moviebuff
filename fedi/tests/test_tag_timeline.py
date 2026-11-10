"""The page every hashtag we publish points at.

A note ends on ``#Movie #Watched`` and each word links to ``/tags/<word>`` on
this server. That address answered 404 — to a reader on a server that does not
rewrite hashtags, and to anyone reading the note here. It now lists what is
filed under the word: posts declaring it in their ``tag`` array, never a
``#word`` that only appears in the text.
"""

import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity, FediRemoteActivity, FediRemoteActor

PEER = "https://peer.example/actors/bob"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


def hashtag(name):
    return {"type": "Hashtag", "name": f"#{name}", "href": f"https://x.example/tags/{name}"}


def gladiator():
    return {"type": "Movie", "name": "Gladiator (2000)", "href": "https://example.com/movies/1"}


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TagTimelineTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.peer = FediRemoteActor.objects.create(
            id=PEER, username="bob", display_name="Bob", host="peer.example"
        )

    def write(self, *words, visibility="public"):
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        payload = {
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.actor.actor_id,
            "object": {
                "id": note_id,
                "type": "Note",
                "content": "watched",
                "tag": [gladiator(), *(hashtag(word) for word in words)],
            },
        }
        FediActivity.objects.create(
            actor=self.actor,
            ap_id=payload["id"],
            type="Create",
            payload=payload,
            visibility=visibility,
        )
        return note_id

    def arrives(self, *words, titled=True, to=(PUBLIC,)):
        note_id = f"https://peer.example/notes/{uuid.uuid4()}"
        activity_id = f"https://peer.example/act/{uuid.uuid4()}"
        tags = [hashtag(word) for word in words]
        if titled:
            tags.append(gladiator())
        FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=activity_id,
            type="Create",
            payload={
                "id": activity_id,
                "type": "Create",
                "actor": PEER,
                "object": {
                    "id": note_id,
                    "type": "Note",
                    "content": "watched elsewhere",
                    "attributedTo": PEER,
                    "to": list(to),
                    "tag": tags,
                },
            },
        )
        return note_id

    def page(self, word="movie"):
        return self.client.get(reverse("tag_timeline", args=[word]))

    @staticmethod
    def card(note_id):
        return f'data-item-key="{note_id}"'

    def test_the_address_a_published_hashtag_names_answers(self):
        response = self.client.get("/tags/movie")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "#movie")

    def test_a_post_filed_under_the_word_is_on_it(self):
        note_id = self.write("Movie", "Watched")

        self.assertContains(self.page(), self.card(note_id))

    def test_a_post_filed_under_another_word_is_not(self):
        note_id = self.write("TV")

        self.assertNotContains(self.page(), self.card(note_id))

    def test_a_longer_word_starting_the_same_is_not_the_word(self):
        note_id = self.write("Movies")

        self.assertNotContains(self.page(), self.card(note_id))

    def test_a_post_for_followers_only_stays_off_it(self):
        note_id = self.write("Movie", visibility="followers")

        self.client.force_login(self.user)
        self.assertNotContains(self.page(), self.card(note_id))

    def test_a_guest_reads_what_other_servers_filed_there(self):
        note_id = self.arrives("movie")

        self.assertContains(self.page(), self.card(note_id))

    def test_another_server_s_post_for_followers_only_stays_off(self):
        note_id = self.arrives("movie", to=(f"{PEER}/followers",))

        self.client.force_login(self.user)
        self.assertNotContains(self.page(), self.card(note_id))

    def test_another_server_s_post_about_nothing_we_catalogue_stays_off(self):
        note_id = self.arrives("movie", titled=False)

        self.client.force_login(self.user)
        self.assertNotContains(self.page(), self.card(note_id))

    def test_the_word_spelled_another_way_leads_to_its_one_address(self):
        response = self.page("Movie")

        self.assertRedirects(response, "/tags/movie", status_code=301)

    def test_an_empty_word_says_so(self):
        self.assertContains(self.page("nothingyet"), "Nothing has been filed under this word yet.")

    def test_an_edit_that_drops_a_word_takes_the_post_off_it(self):
        note_id = self.write("Movie")
        row = FediActivity.objects.get(object_id=note_id)
        row.payload["object"]["tag"] = [gladiator(), hashtag("TV")]
        row.save(update_fields=["payload"])

        self.assertNotContains(self.page(), self.card(note_id))
        self.assertContains(self.page("tv"), self.card(note_id))
