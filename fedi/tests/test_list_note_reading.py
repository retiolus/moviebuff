"""A post that carries a list, told from an entry wherever posts are read."""

import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.answers import answering
from fedi.cards import LIST, note_action
from fedi.models import (
    FediActivity,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediRemoteListItem,
    ListItemUnmatched,
)
from fedi.services.pieces import list_envelope_in
from fedi.shelves import peer_shelves
from moviebuff.shelves import WATCHED, WATCHING, WATCHLIST
from movies.models import Movie
from notifications.models import Notification
from notifications.services import reacted, remote_brief
from notifications.tests.harness import a_peer

PEER = "https://peer.example/users/bob"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
WHEN = "2026-10-17T18:02:11.123456+00:00"


def a_list_note(author, host, *, name, description="", shelf_type=None, linking="", total=0):
    """Return a Note carrying a list of ``total`` titles, shaped as the list's post is sent."""
    note_id = f"https://{host}/notes/{uuid.uuid4()}"
    list_url = f"https://{host}/lists/12/"
    envelope = {
        "id": list_url,
        "type": "Shelf",
        "name": name,
        "content": description,
        "mediaType": "text/plain",
        "published": WHEN,
        "updated": WHEN,
        "attributedTo": author,
        "href": list_url,
        "totalItems": total,
    }
    if shelf_type:
        envelope["shelfType"] = shelf_type
    return {
        "id": note_id,
        "type": "Note",
        "attributedTo": author,
        "url": note_id,
        "to": [PUBLIC],
        "cc": [],
        "content": (
            f"<p><strong>{name}</strong></p><p>{description}</p>"
            + (f'<p><a href="{linking}">{linking}</a></p>' if linking else "")
            + f'<p><a href="{list_url}">{list_url}</a></p>'
        ),
        "published": WHEN,
        "relatedWith": [envelope],
    }


def wrapped(note):
    activity_id = note["id"].replace("/notes/", "/activities/")
    return {
        "id": activity_id,
        "type": "Create",
        "actor": note["attributedTo"],
        "to": note["to"],
        "cc": note["cc"],
        "object": note,
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AListNoteIsReadAsAListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.peer = FediRemoteActor.objects.create(
            id=PEER, username="bob", display_name="Bob", host="peer.example", is_moviebuff=True
        )
        cls.film = Movie.objects.create(tmdb_id=603, title="The Matrix")
        cls.film_url = f"https://example.com/movies/details/{cls.film.id}/"

    def ours(self, name, description="", total=0):
        note = a_list_note(
            self.actor.actor_id, "example.com", name=name, description=description, total=total
        )
        payload = wrapped(note)
        return FediActivity.objects.create(
            actor=self.actor,
            ap_id=payload["id"],
            type="Create",
            payload=payload,
            visibility="public",
        )

    def theirs(self, name, description="", shelf_type=None, linking="", read=()):
        """A peer's list post, the titles ``read`` already read here when it is stored."""
        note = a_list_note(
            PEER,
            "peer.example",
            name=name,
            description=description,
            shelf_type=shelf_type,
            linking=linking,
            total=len(read),
        )
        payload = wrapped(note)
        if read:
            kept = FediRemoteList.objects.create(
                remote_actor=self.peer,
                note_id=note["id"],
                list_id=f"{note['id']}/list",
                href="https://peer.example/lists/12/",
                published=WHEN,
                updated=WHEN,
            )
            for position, title in enumerate(read):
                FediRemoteListItem.objects.create(
                    list=kept, position=position, work_url=f"{note['id']}/{position}", **title
                )
        return FediRemoteActivity.objects.create(
            remote_actor=self.peer, ap_id=payload["id"], type="Create", payload=payload
        )

    def page(self, url):
        self.client.force_login(self.user)
        return self.client.get(url).content.decode()

    @staticmethod
    def card(row):
        return f'data-item-key="{row.object_id}"'

    def test_a_list_note_is_filed_as_a_list_whatever_its_title_says(self):
        ours = self.ours("Movies I watched")
        theirs = self.theirs("Movies I watched")

        self.assertEqual(note_action(ours.payload["object"]), LIST)
        self.assertEqual(ours.action, "list")
        self.assertEqual(theirs.action, "list")

    def test_a_list_note_is_on_no_shelf_and_in_the_activity_tab(self):
        row = self.ours("Movies I watched")
        profile = reverse("actor", args=["alice"])

        self.assertIn(self.card(row), self.page(f"{profile}?tab=activity"))
        for shelf in (WATCHED, WATCHING, WATCHLIST):
            with self.subTest(shelf=shelf):
                self.assertNotIn(self.card(row), self.page(f"{profile}?tab={shelf}&view=activity"))

    def test_a_list_note_holding_no_film_or_series_stays_off_every_server(self):
        ours = self.ours("Slow ones", description=f"Start with {self.film_url}")
        theirs = self.theirs("Slow ones", linking=self.film_url)
        books = self.theirs("Read ones", read=[{"unmatched": ListItemUnmatched.OTHER}])

        html = self.page(reverse("network_timeline"))
        for row in (ours, theirs, books):
            with self.subTest(row=row.object_id):
                self.assertFalse(row.about_a_title)
                self.assertNotIn(self.card(row), html)

    def test_a_list_note_holding_a_film_or_series_is_on_every_server_with_its_answers(self):
        ours = self.ours("Slow ones")
        theirs = self.theirs("Slow ones", read=[{"movie": self.film}])
        answer = {
            "id": f"https://peer.example/notes/{uuid.uuid4()}",
            "type": "Note",
            "attributedTo": PEER,
            "to": [PUBLIC],
            "inReplyTo": ours.object_id,
            "content": "<p>Good picks.</p>",
        }
        answered = FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=f"{answer['id']}/create",
            type="Create",
            payload={
                "id": f"{answer['id']}/create",
                "type": "Create",
                "actor": PEER,
                "object": answer,
            },
        )
        # Its first title, written as the list's post is: edited in place.
        ours.payload["object"]["relatedWith"][0]["totalItems"] = 1
        ours.save(update_fields=["payload"])

        html = self.page(reverse("network_timeline"))
        for row in (ours, theirs, answered):
            with self.subTest(row=row.object_id):
                row.refresh_from_db()
                self.assertTrue(row.about_a_title)
                self.assertIn(self.card(row), html)

    def test_a_list_note_stays_off_tag_pages(self):
        ours = self.ours("#Movie nights")
        theirs = self.theirs("#Movie nights")

        self.assertEqual((ours.hashtags, theirs.hashtags), ("", ""))
        html = self.page(reverse("tag_timeline", args=["movie"]))
        self.assertNotIn(self.card(ours), html)
        self.assertNotIn(self.card(theirs), html)

    def test_a_peers_list_note_files_under_no_title_even_linking_one_of_ours(self):
        row = self.theirs("Movies I watched", linking=self.film_url)

        self.assertEqual((row.movie, row.show), (None, None))
        shelves = peer_shelves(self.peer)
        self.assertEqual([shelves[shelf] for shelf in (WATCHED, WATCHING, WATCHLIST)], [[], [], []])

    def test_a_neodb_shelf_with_a_shelf_type_is_not_a_list(self):
        row = self.theirs("Want to watch", shelf_type="wishlist")
        note = row.payload["object"]

        self.assertEqual(list_envelope_in(note), {})
        self.assertNotEqual(note_action(note), LIST)
        self.assertNotEqual(row.action, "list")

    def test_a_reply_to_a_list_names_the_list(self):
        posted = self.ours("Films for a rainy Sunday")
        reply = {
            "id": f"https://peer.example/notes/{uuid.uuid4()}",
            "type": "Note",
            "attributedTo": PEER,
            "inReplyTo": posted.object_id,
            "content": "<p>Good picks.</p>",
        }

        said = answering([reply], reader=self.user)

        self.assertEqual(said[reply["id"]]["title"], "Films for a rainy Sunday")

    def test_a_like_of_a_list_is_filed_under_its_name(self):
        posted = self.ours("Films for a rainy Sunday", description="Slow ones.")

        reacted(
            "Like", posted.object_id, remote_brief(a_peer(PEER)), "https://peer.example/likes/1"
        )

        line = Notification.objects.get(recipient=self.user)
        self.assertEqual(line.subject_text, "Films for a rainy Sunday")
