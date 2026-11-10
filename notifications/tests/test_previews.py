"""A notification line draws a post only for a reader who may still read it.

An answer's line is drawn from the post its whole thread hangs from, which is
often somebody else's: what the line shows of it is that post as it stands, so
it is shown under the rule the feed reads that post by.
"""

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediBlocking, FediFollowing, FediReply
from fedi.services.list_notes import ListHeader, write_list_note
from fedi.utils import absolute_url
from notifications import services as notify
from notifications.selectors import group_stream, lines_for

from .harness import PUBLIC, a_member, a_post

PEER = "https://peer.example/users/bob"


def a_peer_actor():
    """How ``services.notify`` is handed whoever acted."""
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
class ANotificationDrawsOnlyWhatItsReaderMayReadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.carol = a_member("carol")

    def follow_carol(self):
        FediFollowing.objects.create(
            actor=self.alice.fediactor,
            remote_actor_id=self.carol.fediactor.actor_id,
            state=FediFollowing.ACCEPTED,
        )

    def answered_under(self, note_id):
        """Alice answers Carol's post, and a peer answers Alice: she is told about her answer."""
        mine = FediReply.objects.create(
            parent_note_id=note_id,
            ap_id=f"https://example.com/replies/{self.alice.pk}",
            author_actor_id=self.alice.fediactor.actor_id,
            content_html="<p>Me too</p>",
            raw={"to": [PUBLIC]},
            published=timezone.now(),
        )
        theirs = FediReply.objects.create(
            parent_note_id=note_id,
            parent_reply=mine,
            in_reply_to=mine.ap_id,
            depth=2,
            ap_id=f"{PEER}/replies/1",
            author_actor_id=PEER,
            author_username="bob",
            content_html="<p>Same here</p>",
            raw={"to": [PUBLIC], "inReplyTo": mine.ap_id},
            published=timezone.now(),
        )
        self.assertTrue(notify.replied(theirs, a_peer_actor()))

    def preview(self):
        (line,) = lines_for(list(group_stream(self.alice)), self.alice)
        return line["preview"]

    def test_a_reply_line_draws_no_post_its_reader_no_longer_follows(self):
        note_id = a_post(self.carol, visibility="followers")
        self.follow_carol()
        self.answered_under(note_id)
        self.assertEqual(self.preview()["title"], "Dune (2021)")

        FediFollowing.objects.filter(actor=self.alice.fediactor).delete()

        preview = self.preview()
        self.assertEqual((preview["title"], preview["poster"]), ("", ""))
        self.assertEqual(preview["words"], "Same here")

    def test_a_reply_line_draws_nothing_across_a_block(self):
        note_id = a_post(self.carol)
        self.answered_under(note_id)
        self.assertEqual(self.preview()["title"], "Dune (2021)")

        FediBlocking.objects.create(
            actor=self.carol.fediactor, remote_actor_id=self.alice.fediactor.actor_id
        )

        preview = self.preview()
        self.assertEqual((preview["title"], preview["poster"]), ("", ""))
        self.assertEqual(preview["words"], "Same here")

    def test_a_reply_line_draws_no_followers_only_list_its_reader_no_longer_follows(self):
        url = absolute_url(reverse("list_detail", args=[1]))
        act, _ = write_list_note(
            owner=self.carol,
            header=ListHeader(
                url=url,
                items_url=f"{url}items",
                title="Films for a rainy day",
                description="Short ones.",
                visibility="followers",
                created_at=timezone.now(),
                updated_at=timezone.now(),
            ),
            works=[],
            activity=None,
            note_uuid=None,
            announce=True,
        )
        self.follow_carol()
        self.answered_under(act.payload["object"]["id"])
        self.assertEqual(self.preview()["title"], "Films for a rainy day")

        FediFollowing.objects.filter(actor=self.alice.fediactor).delete()

        preview = self.preview()
        self.assertEqual((preview["title"], preview["poster"]), ("", ""))
        self.assertEqual(preview["words"], "Same here")

    def test_a_like_line_still_draws_the_readers_own_post(self):
        note_id = a_post(self.alice, visibility="followers")
        notify.reacted("Like", note_id, a_peer_actor(), f"{PEER}#likes/1")

        preview = self.preview()
        self.assertEqual(preview["title"], "Dune (2021)")
        self.assertEqual(preview["href"], note_id)
