"""A note has to say where the conversation under it lives."""

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from fedi.models import FediActivity, FediLike, FediReaction, FediReply, FediShare
from fedi.services.note_collections import note_collections, served
from fedi.utils import absolute_url
from movies.tests.factories import logged

AP_ACCEPT = "application/activity+json"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
NOTE_UUID = "11111111-1111-1111-1111-111111111111"
CAROL = "https://remote.example/users/carol"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    ALLOWED_HOSTS=["example.com"],
)
class NoteRepliesCollectionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.note_id = absolute_url(f"/notes/{NOTE_UUID}")
        cls.activity = FediActivity.objects.create(
            actor=cls.user.fediactor,
            ap_id=absolute_url("/activities/22222222-2222-2222-2222-222222222222"),
            type="Create",
            payload={
                "type": "Create",
                "object": {"id": cls.note_id, "type": "Note", "content": "Watched Heat."},
            },
        )

    def answer(self, ap_id, *, in_reply_to=None, deleted=False):
        return FediReply.objects.create(
            parent=self.activity,
            parent_note_id=self.note_id,
            in_reply_to=in_reply_to or self.note_id,
            ap_id=ap_id,
            author_actor_id=CAROL,
            author_username="carol",
            content_html="<p>Yes.</p>",
            published=timezone.now(),
            deleted_at=timezone.now() if deleted else None,
        )

    def get(self, path):
        return self.client.get(
            path,
            HTTP_ACCEPT=AP_ACCEPT,
            HTTP_HOST="example.com",
            HTTP_X_FORWARDED_PROTO="https",
        )

    def test_the_collection_lists_what_answers_the_note(self):
        self.answer(f"{CAROL}/notes/1")
        self.answer(f"{CAROL}/notes/2")

        with CaptureQueriesContext(connection) as queries:
            data = self.get(f"/notes/{NOTE_UUID}/replies").json()

        # A swarm of peers reads this: the note is found by its indexed address, never a scan.
        self.assertFalse([q for q in queries if '"payload" #>' in q["sql"]])
        self.assertEqual(data["type"], "Collection")
        self.assertEqual(data["id"], absolute_url(f"/notes/{NOTE_UUID}/replies"))
        self.assertEqual(data["totalItems"], 2)
        # Addresses, not the words: most of a thread was written elsewhere, and
        # serving it from here would be republishing it under our name.
        self.assertEqual(data["items"], [f"{CAROL}/notes/1", f"{CAROL}/notes/2"])

    def test_an_answer_to_an_answer_belongs_to_that_answer_not_to_the_note(self):
        first = self.answer(f"{CAROL}/notes/1")
        self.answer(f"{CAROL}/notes/2", in_reply_to=first.ap_id)

        data = self.get(f"/notes/{NOTE_UUID}/replies").json()

        self.assertEqual(data["items"], [f"{CAROL}/notes/1"])

    def test_a_withdrawn_answer_is_not_listed(self):
        self.answer(f"{CAROL}/notes/1", deleted=True)

        data = self.get(f"/notes/{NOTE_UUID}/replies").json()

        self.assertEqual(data["totalItems"], 0)

    def test_a_note_nobody_here_published_has_no_collection(self):
        response = self.get("/notes/33333333-3333-3333-3333-333333333333/replies")

        self.assertEqual(response.status_code, 404)

    def test_a_browser_is_not_served_a_collection(self):
        response = self.client.get(
            f"/notes/{NOTE_UUID}/replies", HTTP_ACCEPT="text/html", HTTP_HOST="example.com"
        )

        self.assertEqual(response.status_code, 404)

    def react(self):
        """Carol, elsewhere, likes and boosts twice, once for her followers; Bea, here, likes and
        boosts.
        """
        FediLike.objects.create(
            parent_note_id=self.note_id, ap_id=f"{CAROL}#likes/1", actor_id=CAROL
        )
        for number, to in ((1, [PUBLIC]), (2, [f"{CAROL}/followers"])):
            FediShare.objects.create(
                parent_note_id=self.note_id,
                ap_id=f"{CAROL}/statuses/{number}/activity",
                actor_id=CAROL,
                raw={"type": "Announce", "actor": CAROL, "to": to, "object": self.note_id},
            )
        bea = get_user_model().objects.create_user(username="bea", password="pwd").fediactor
        boost = {"id": absolute_url("/activities/b"), "type": "Announce", "object": self.note_id}
        FediReaction.objects.create(
            actor=bea, kind=FediReaction.LIKE, object_id=self.note_id, ap_id=f"{bea.actor_id}#l"
        )
        FediReaction.objects.create(
            actor=bea,
            kind=FediReaction.ANNOUNCE,
            object_id=self.note_id,
            ap_id=boost["id"],
            activity=FediActivity.objects.create(
                actor=bea, ap_id=boost["id"], type="Announce", payload=boost
            ),
        )
        return bea

    def test_a_note_names_its_collections_the_way_mastodon_reads_them(self):
        replies = absolute_url(f"/notes/{NOTE_UUID}/replies")
        self.react()

        collections = note_collections(NOTE_UUID, {"to": [PUBLIC]})

        self.assertEqual(
            collections,
            {
                # Reactions from here count as much as those from elsewhere.
                "likes": {"id": f"{self.note_id}/likes", "type": "Collection", "totalItems": 2},
                # A boost kept to its author's followers is not one this server shows.
                "shares": {"id": f"{self.note_id}/shares", "type": "Collection", "totalItems": 2},
                # Mastodon reads a collection with neither ``first`` nor ``items`` as empty.
                "replies": {"id": replies, "type": "Collection", "first": f"{replies}?page=1"},
            },
        )
        for collection, size in (("likes", 2), ("shares", 2)):
            with self.subTest(collection=collection):
                served = self.get(f"/notes/{NOTE_UUID}/{collection}").json()
                self.assertEqual((served["totalItems"], len(served["items"])), (size, size))

    def test_a_note_kept_to_a_few_names_its_answers_by_address_only(self):
        # Its first page is not served to Mastodon's own actor, which reads in the server's name.
        collections = note_collections(NOTE_UUID, {"to": [self.user.fediactor.followers_url]})

        self.assertEqual(
            collections["replies"],
            {"id": absolute_url(f"/notes/{NOTE_UUID}/replies"), "type": "Collection"},
        )

    def test_a_new_note_counts_nothing_and_asks_nothing(self):
        self.react()

        with self.assertNumQueries(0):
            collections = note_collections(NOTE_UUID, {"to": [PUBLIC]}, new=True)

        self.assertEqual(collections["likes"]["totalItems"], 0)

    def test_the_first_page_of_answers_is_where_the_note_says(self):
        self.answer(f"{CAROL}/notes/1")
        replies = absolute_url(f"/notes/{NOTE_UUID}/replies")

        page = self.get(f"/notes/{NOTE_UUID}/replies?page=1").json()

        self.assertEqual(
            {key: page[key] for key in ("id", "type", "partOf", "items")},
            {
                "id": f"{replies}?page=1",
                "type": "CollectionPage",
                "partOf": replies,
                "items": [f"{CAROL}/notes/1"],
            },
        )
        self.assertEqual(self.get(f"/notes/{NOTE_UUID}/replies?page=2").status_code, 404)

    def test_a_note_served_counts_what_it_has_now_whatever_was_stored(self):
        # Stored as notes were sent before: no count, and answers Mastodon read as none.
        self.react()

        for path, note_in in (
            (f"/notes/{NOTE_UUID}", lambda data: data),
            ("/activities/22222222-2222-2222-2222-222222222222", lambda data: data["object"]),
            ("/users/alice/outbox?page=1", lambda data: data["orderedItems"][0]["object"]),
        ):
            with self.subTest(path=path):
                note = note_in(self.get(path).json())

                self.assertEqual(note["likes"]["totalItems"], 2)
                self.assertEqual(note["shares"]["totalItems"], 2)
                self.assertEqual(
                    note["replies"]["first"], absolute_url(f"/notes/{NOTE_UUID}/replies?page=1")
                )
                self.assertEqual(note["content"], "Watched Heat.")
        self.activity.refresh_from_db()
        self.assertNotIn("likes", self.activity.payload["object"])

    def test_serving_a_page_of_notes_counts_them_all_at_once(self):
        self.react()
        mine = [self.activity.payload] * 3
        elsewhere = {
            "type": "Create",
            "object": {"id": f"https://peer.example/notes/{NOTE_UUID}", "type": "Note"},
        }
        withdrawn = {"type": "Delete", "object": {"id": self.note_id, "type": "Tombstone"}}
        boosted = {"type": "Announce", "object": self.note_id}

        with self.assertNumQueries(3):
            notes = served([*mine, elsewhere, withdrawn, boosted])

        self.assertEqual([note["object"]["likes"]["totalItems"] for note in notes[:3]], [2] * 3)
        # Another MovieBuff's note has the same path, and is not ours to count; a tombstone and a
        # boost carry no collections.
        self.assertEqual(notes[3:], [elsewhere, withdrawn, boosted])

    def test_a_published_viewing_carries_them(self):
        from movies.models import Movie

        movie = Movie.objects.create(title="Heat", tmdb_id=949)
        watched = logged(user=self.user, movie=movie, watched_date=timezone.now())
        watched.refresh_from_db()

        note = watched.activity.payload["object"]

        self.assertIn("likes", note)
        self.assertIn("shares", note)
        self.assertIn("replies", note)
        self.assertEqual(
            note["replies"]["id"],
            absolute_url(f"/notes/{watched.fedi_review_uuid}/replies"),
        )
