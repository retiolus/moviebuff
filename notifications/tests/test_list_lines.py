"""A notification about a list's post names the list and shows its first poster."""

from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediReply
from lists.services import QUIET, list_create, list_publish
from movies.models import Movie
from notifications import services as notify
from notifications.selectors import group_stream, lines_for

from .harness import PUBLIC, a_member

PEER = "https://peer.example/users/bob"


def a_peer_actor():
    return {
        "actor_id": PEER,
        "name": "Bob",
        "handle": "@bob@peer.example",
        "avatar": "",
        "url": "/remote/peer.example/bob",
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ANotificationAboutAListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.film = Movie.objects.create(
            tmdb_id=438631, title="Dune", overview="", tmdb_poster_path="/dune.jpg"
        )
        lst = list_create(
            owner=cls.alice,
            title="Desert films",
            visibility="public",
            first_work=cls.film,
            by=cls.alice,
        )
        lst.refresh_from_db()
        list_publish(list_id=lst.pk, now=lst.updated_at + QUIET)
        lst.refresh_from_db()
        cls.note_id = lst.activity.payload["object"]["id"]

    def preview(self):
        (line,) = lines_for(list(group_stream(self.alice)), self.alice)
        return line["preview"]

    def test_a_like_of_a_list_shows_its_name_and_poster(self):
        self.assertIsNotNone(
            notify.reacted("Like", self.note_id, a_peer_actor(), f"{PEER}/likes/1")
        )

        preview = self.preview()

        self.assertEqual(preview["title"], "Desert films")
        self.assertEqual(preview["poster"], self.film.poster_url_card)

    def test_a_reply_to_a_list_shows_its_name(self):
        reply = FediReply.objects.create(
            parent_note_id=self.note_id,
            in_reply_to=self.note_id,
            ap_id=f"{PEER}/replies/1",
            author_actor_id=PEER,
            author_username="bob",
            content_html="<p>Add Lawrence of Arabia</p>",
            raw={"to": [PUBLIC], "inReplyTo": self.note_id},
            published=timezone.now(),
        )
        self.assertTrue(notify.replied(reply, a_peer_actor()))

        preview = self.preview()

        self.assertEqual(preview["title"], "Desert films")
        self.assertIn("Lawrence of Arabia", preview["words"])
