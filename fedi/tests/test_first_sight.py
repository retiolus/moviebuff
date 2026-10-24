"""What a peer that has never seen a note is shown.

An edit rewrites a note's activity in place, so an entry somebody keeps up to date
is stored as an ``Update`` from its second tick onward. Offered under that verb
to a server holding no copy, it is discarded in silence — Takahe looks the post
up with ``create=False`` and swallows the ``DoesNotExist``. So every surface that
shows a note to somebody who has not got it says ``Create``: the outbox anyone
may walk, and the catch-up a new follower is sent. ``Update`` stays for the live
delivery that has a copy to correct.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediFollower
from fedi.services.notes import as_first_sight
from movies.models import Movie, Watched


class AsFirstSightTests(TestCase):
    def test_an_edit_of_a_note_reads_as_a_create(self):
        payload = {"type": "Update", "object": {"type": "Note", "id": "n1"}, "actor": "a"}

        self.assertEqual(as_first_sight(payload)["type"], "Create")

    def test_the_object_is_carried_over_untouched(self):
        obj = {"type": "Note", "id": "n1", "updated": "2026-09-17T20:55:57+00:00"}
        out = as_first_sight({"type": "Update", "object": obj, "actor": "a"})

        self.assertEqual(out["object"], obj)
        self.assertEqual(out["actor"], "a")

    def test_a_create_is_handed_back_as_it_stands(self):
        payload = {"type": "Create", "object": {"type": "Note"}}

        self.assertIs(as_first_sight(payload), payload)

    def test_what_is_not_an_edited_note_is_left_alone(self):
        for payload in (
            {"type": "Announce", "object": "https://peer.example/notes/1"},
            {"type": "Update", "object": {"type": "Person", "id": "p"}},
            {"type": "Delete", "object": {"type": "Tombstone"}},
            {"type": "Update", "object": "https://peer.example/notes/1"},
        ):
            self.assertIs(as_first_sight(payload), payload)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class CatchUpReachesEditedEntriesTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        self.movie = Movie.objects.create(tmdb_id=1, title="Her", release_date="2013-12-18")

    def _follower(self):
        return FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://peer.example/users/bob",
            inbox="https://peer.example/users/bob/inbox",
            shared_inbox="",
            display_name="bob",
            avatar_url="",
            state=FediFollower.ACCEPTED,
        )

    def test_an_entry_edited_since_it_was_published_is_still_sent(self):
        # The entry is made, then changed — which is what turns its stored
        # activity into an Update and used to take it out of the catch-up.
        watched = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        watched.rating = 4.0
        watched.save()
        act = FediActivity.objects.filter(actor=self.actor).order_by("-id").first()
        self.assertEqual(act.type, "Update")

        from fedi import tasks

        fol = self._follower()
        with patch.object(tasks.deliver_activity, "delay") as delay:
            tasks.backfill_posts(fol.id)

        sent = [c.args[0] for c in delay.call_args_list]
        self.assertIn(act.id, sent)
        self.assertTrue(all(c.kwargs.get("first_sight") for c in delay.call_args_list))

    def test_the_catch_up_shows_it_under_the_verb_a_stranger_can_read(self):
        watched = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        watched.rating = 4.0
        watched.save()
        act = FediActivity.objects.filter(actor=self.actor).order_by("-id").first()

        self.assertEqual(as_first_sight(act.payload)["type"], "Create")
        self.assertEqual(act.payload["type"], "Update")  # the row itself is untouched

    def test_the_outbox_offers_it_the_same_way(self):
        # The outbox is the other half: a peer that discovers this account later
        # walks it instead of being sent a catch-up, and would drop every edited
        # entry for exactly the same reason.
        watched = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        watched.rating = 4.0
        watched.save()

        resp = self.client.get(
            "/users/alice/outbox?page=1", HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(resp.status_code, 200)
        items = resp.json()["orderedItems"]
        notes = [i for i in items if isinstance(i.get("object"), dict)]
        self.assertTrue(notes)
        self.assertEqual({i["type"] for i in notes}, {"Create"})
