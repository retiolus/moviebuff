"""What a peer that has never seen a note is shown.

An edited entry is stored as an ``Update``, which Takahe discards for a post it does not hold.
"""

from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, FediFollower, FediRemoteActor
from fedi.services.notes import as_first_sight
from movies.models import Movie
from movies.tests.factories import corrected, logged


class AsFirstSightTests(SimpleTestCase):
    def test_an_edit_of_a_note_reads_as_a_create(self):
        payload = {"type": "Update", "object": {"type": "Note", "id": "n1"}, "actor": "a"}

        self.assertEqual(as_first_sight(payload)["type"], "Create")

    def test_a_post_offered_as_new_carries_no_updated_on_the_note_or_the_activity(self):
        piece = {"type": "Rating", "updated": "2026-09-17T20:55:57+00:00"}
        obj = {
            "type": "Note",
            "id": "n1",
            "published": "2026-09-01T10:00:00+00:00",
            "updated": "2026-09-17T20:55:57+00:00",
            "relatedWith": [piece],
        }
        payload = {
            "type": "Update",
            "object": obj,
            "actor": "a",
            "published": "2026-09-01T10:00:00+00:00",
            "updated": "2026-09-17T20:55:57+00:00",
        }

        out = as_first_sight(payload)

        self.assertNotIn("updated", out)
        self.assertNotIn("updated", out["object"])
        self.assertEqual(out["published"], "2026-09-01T10:00:00+00:00")
        self.assertEqual(out["object"]["published"], "2026-09-01T10:00:00+00:00")
        self.assertEqual(out["object"]["relatedWith"], [piece])
        self.assertEqual(out["actor"], "a")
        self.assertEqual(payload["type"], "Update")
        self.assertIn("updated", payload)
        self.assertIn("updated", obj)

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
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.movie = Movie.objects.create(tmdb_id=1, title="Her", release_date="2013-12-18")

    def _follower(self):
        FediRemoteActor.objects.create(
            id="https://peer.example/users/bob",
            username="bob",
            host="peer.example",
            is_moviebuff=True,
        )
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
        # Editing turns the stored activity into an Update, which a server holding no copy
        # discards in silence.
        watched = logged(user=self.user, movie=self.movie, watched_date=timezone.now())
        corrected(watched, rating=4.0)
        act = FediActivity.objects.filter(actor=self.actor).order_by("-id").first()
        self.assertEqual(act.type, "Update")

        from fedi import tasks

        fol = self._follower()
        with patch.object(tasks.deliver_activity, "apply_async") as queued:
            tasks.backfill_posts(fol.id)

        sent = [c.kwargs["args"][0] for c in queued.mock_calls]
        self.assertIn(act.id, sent)

    def test_the_catch_up_shows_it_under_the_verb_a_stranger_can_read(self):
        watched = logged(user=self.user, movie=self.movie, watched_date=timezone.now())
        corrected(watched, rating=4.0)
        act = FediActivity.objects.filter(actor=self.actor).order_by("-id").first()

        self.assertEqual(as_first_sight(act.payload)["type"], "Create")
        self.assertEqual(act.payload["type"], "Update")  # the row itself is untouched

    def test_the_outbox_and_the_catch_up_offer_an_edited_entry_unedited(self):
        watched = logged(user=self.user, movie=self.movie, watched_date=timezone.now())
        corrected(watched, rating=4.0)
        act = FediActivity.objects.filter(actor=self.actor).order_by("-id").first()
        self.assertIn("updated", act.payload["object"])

        from fedi import tasks

        fol = self._follower()
        with patch.object(tasks, "post_activity", return_value=Mock(status_code=202)) as sent:
            tasks.deliver_activity(act.id, fol.id)
        caught_up = sent.call_args.args[2]

        resp = self.client.get(
            "/users/alice/outbox?page=1", HTTP_ACCEPT="application/activity+json"
        )
        walked = next(i for i in resp.json()["orderedItems"] if i["id"] == act.ap_id)

        for offered in (caught_up, walked):
            # Under the id the post was created with, which a peer that saw it already knows.
            self.assertEqual(offered["id"], act.ap_id)
            self.assertEqual(offered["type"], "Create")
            self.assertNotIn("updated", offered)
            self.assertNotIn("updated", offered["object"])

    def test_the_outbox_offers_it_the_same_way(self):
        watched = logged(user=self.user, movie=self.movie, watched_date=timezone.now())
        corrected(watched, rating=4.0)

        resp = self.client.get(
            "/users/alice/outbox?page=1", HTTP_ACCEPT="application/activity+json"
        )
        self.assertEqual(resp.status_code, 200)
        items = resp.json()["orderedItems"]
        notes = [i for i in items if isinstance(i.get("object"), dict)]
        self.assertTrue(notes)
        self.assertEqual({i["type"] for i in notes}, {"Create"})
