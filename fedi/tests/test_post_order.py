"""A peer's posts come out in the order they were written, not the order we stored them."""

import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediFollowing, FediRemoteActivity, FediRemoteActor
from fedi.services.remote_sync import record_remote_activity

PEER = "https://peer.example/actors/bob"


def note(content, *, published=None, note_id=None):
    obj = {
        "id": note_id or f"https://peer.example/notes/{uuid.uuid4()}",
        "type": "Note",
        "content": content,
        "attributedTo": PEER,
    }
    if published is not None:
        obj["published"] = published.isoformat()
    return {
        "id": f"https://peer.example/act/{uuid.uuid4()}",
        "type": "Create",
        "actor": PEER,
        "object": obj,
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class PostOrderTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.viewer = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.viewer.userprofile
        profile.fedi_enabled = True
        profile.save()
        FediRemoteActor.objects.create(
            id=PEER,
            username="bob",
            display_name="Bob",
            host="peer.example",
            is_moviebuff=True,
        )
        FediFollowing.objects.create(
            actor=cls.viewer.fediactor,
            remote_actor_id=PEER,
            state=FediFollowing.ACCEPTED,
        )
        cls.now = timezone.now()

    def feed(self):
        self.client.force_login(self.viewer)
        return self.client.get(reverse("subscribed_timeline")).content.decode()

    def test_a_post_is_dated_by_what_it_says(self):
        written = self.now - timedelta(days=4)

        record_remote_activity(PEER, note("older", published=written))

        self.assertEqual(FediRemoteActivity.objects.get().published_at, written)

    def test_a_post_claiming_to_be_written_tomorrow_is_dated_today(self):
        record_remote_activity(PEER, note("liar", published=self.now + timedelta(days=1)))

        stored = FediRemoteActivity.objects.get()
        self.assertLessEqual(stored.published_at, timezone.now())

    def test_a_post_dated_where_no_database_could_give_it_back_is_dated_on_arrival(self):
        for moment in (
            "0001-01-01T00:00:00+15:00",
            "9999-12-31T23:59:59-15:00",
            "2026-02-30T10:00:00+00:00",
        ):
            with self.subTest(moment):
                FediRemoteActivity.objects.all().delete()
                post = note("odd")
                post["object"]["published"] = moment

                record_remote_activity(PEER, post)

                stored = FediRemoteActivity.objects.get()
                self.assertGreaterEqual(stored.published_at, self.now)
                self.assertIsNone(stored.marked_at)

    def test_a_post_that_says_no_time_is_dated_when_it_reached_us(self):
        record_remote_activity(PEER, note("silent"))

        stored = FediRemoteActivity.objects.get()
        self.assertIsNotNone(stored.published_at)
        self.assertAlmostEqual(stored.published_at, stored.created_at, delta=timedelta(seconds=5))

    def test_an_outbox_read_backwards_still_reads_forwards(self):
        # An outbox is served newest first, so a walk that reads one stores the
        # newest post first and the oldest last. Ordering by arrival therefore
        # turned an account's history upside down.
        record_remote_activity(PEER, note("newest", published=self.now - timedelta(hours=8)))
        record_remote_activity(PEER, note("oldest", published=self.now - timedelta(days=4)))

        html = self.feed()

        self.assertLess(html.index("newest"), html.index("oldest"))

    def test_the_same_holds_on_the_page_of_whoever_wrote_them(self):
        record_remote_activity(PEER, note("newest", published=self.now - timedelta(hours=8)))
        record_remote_activity(PEER, note("oldest", published=self.now - timedelta(days=4)))

        html = self.client.get(
            reverse("remote_profile", args=["peer.example", "bob"])
        ).content.decode()

        self.assertLess(html.index("newest"), html.index("oldest"))

    def test_an_edit_is_dated_when_it_was_edited(self):
        note_id = "https://peer.example/notes/1"
        record_remote_activity(
            PEER, note("first", published=self.now - timedelta(days=4), note_id=note_id)
        )
        edited = self.now - timedelta(minutes=5)

        record_remote_activity(
            PEER,
            {
                **note("second", published=edited, note_id=note_id),
                "type": "Update",
            },
        )

        latest = FediRemoteActivity.objects.order_by("-id").first()
        self.assertEqual(latest.published_at, edited)

    def test_a_row_stored_before_the_column_existed_still_has_a_place(self):
        record_remote_activity(PEER, note("undated", published=self.now - timedelta(days=2)))
        FediRemoteActivity.objects.update(published_at=None)

        # Nothing raises and nothing vanishes: the arrival stands in.
        self.assertIn("undated", self.feed())
