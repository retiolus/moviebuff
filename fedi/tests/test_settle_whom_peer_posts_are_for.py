"""Migration 0055 reads again who the posts and reviews already held are for.

0053 filled a review's audience from whichever of its note's posts it met
first, so a review whose note was later narrowed by an edit stayed public; and
nothing kept the names a post is addressed to beside it.
"""

import importlib

from django.apps import apps
from django.test import TestCase

from fedi.models import FediRemoteActivity, FediRemoteActor, FediRemoteReview, FediReply
from movies.models import Movie

PEER = "https://peer.example/users/bob"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
FOLLOWERS = f"{PEER}/followers"
NOTE = f"{PEER}/notes/1"

settle = importlib.import_module("fedi.migrations.0055_settle_whom_peer_posts_are_for").settle


class SettleWhomPeerPostsAreForTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.peer = FediRemoteActor.objects.create(id=PEER, username="bob", host="peer.example")

    def post(self, ap_id, kind, *, to, note=None):
        return FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=ap_id,
            type=kind,
            payload={
                "id": ap_id,
                "type": kind,
                "actor": PEER,
                "to": to,
                "object": note or {"id": NOTE, "type": "Note", "content": "x"},
            },
        )

    def test_a_review_takes_the_audience_of_the_post_that_stands(self):
        self.post(f"{PEER}/act/1", "Create", to=[PUBLIC])
        self.post(f"{PEER}/act/2", "Update", to=[FOLLOWERS])
        review = FediRemoteReview.objects.create(
            ap_id=NOTE,
            remote_actor=self.peer,
            movie=Movie.objects.create(tmdb_id=1, title="Gladiator"),
            rating=4,
            audience="public",
        )

        settle(apps, None)

        review.refresh_from_db()
        self.assertEqual(review.audience, "followers")

    def test_a_post_held_from_before_keeps_the_names_it_is_addressed_to(self):
        row = self.post(f"{PEER}/act/1", "Create", to=["https://example.com/users/alice"])
        FediRemoteActivity.objects.filter(pk=row.pk).update(addressees="")

        settle(apps, None)

        row.refresh_from_db()
        self.assertEqual(row.addressees, " https://example.com/users/alice ")

    def test_a_bare_answer_is_addressed_as_the_post_that_carried_it(self):
        answer_id = f"{PEER}/notes/2"
        self.post(
            f"{PEER}/act/3",
            "Create",
            to=[FOLLOWERS],
            note={"id": answer_id, "type": "Note", "inReplyTo": "https://example.com/notes/x"},
        )
        answer = FediReply.objects.create(
            parent_note_id="https://example.com/notes/x",
            ap_id=answer_id,
            author_actor_id=PEER,
            published="2026-10-20T10:00:00Z",
            raw={"id": answer_id, "type": "Note"},
        )
        self.assertEqual(answer.audience, "public")

        settle(apps, None)

        answer.refresh_from_db()
        self.assertEqual(answer.audience, "followers")
        self.assertEqual(answer.raw["to"], [FOLLOWERS])
