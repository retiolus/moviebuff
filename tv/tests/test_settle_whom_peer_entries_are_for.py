"""Migration tv.0027 gives a peer's TV entry the audience of the post that stands.

tv.0024 filled the column from whichever of a note's posts it met first, so an
entry whose note was later narrowed by an edit stayed public.
"""

import importlib

from django.apps import apps
from django.test import TestCase

from fedi.models import FediRemoteActivity, FediRemoteActor
from tv.models import FediRemoteTvReview, TvShow

PEER = "https://peer.example/users/bob"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
FOLLOWERS = f"{PEER}/followers"
NOTE = f"{PEER}/notes/1"

settle = importlib.import_module(
    "tv.migrations.0027_a_peer_s_mark_read_from_the_post_that_stands"
).settle


class SettleWhomPeerEntriesAreForTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.peer = FediRemoteActor.objects.create(id=PEER, username="bob", host="peer.example")

    def post(self, ap_id, kind, *, to):
        FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=ap_id,
            type=kind,
            payload={
                "id": ap_id,
                "type": kind,
                "actor": PEER,
                "to": to,
                "object": {"id": NOTE, "type": "Note", "content": "x"},
            },
        )

    def test_an_entry_takes_the_audience_of_the_post_that_stands(self):
        self.post(f"{PEER}/act/1", "Create", to=[PUBLIC])
        self.post(f"{PEER}/act/2", "Update", to=[FOLLOWERS])
        entry = FediRemoteTvReview.objects.create(
            ap_id=NOTE,
            remote_actor=self.peer,
            show=TvShow.objects.create(tmdb_id=1, title="Severance"),
            watch_state="complete",
            audience="public",
        )

        settle(apps, None)

        entry.refresh_from_db()
        self.assertEqual(entry.audience, "followers")

    def test_an_entry_whose_post_is_not_held_is_left_as_it_was(self):
        entry = FediRemoteTvReview.objects.create(
            ap_id=f"{PEER}/notes/gone",
            remote_actor=self.peer,
            show=TvShow.objects.create(tmdb_id=2, title="Dark"),
            watch_state="complete",
            audience="public",
        )

        settle(apps, None)

        entry.refresh_from_db()
        self.assertEqual(entry.audience, "public")
