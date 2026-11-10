"""A peer naming a member in something that answers nothing we hold."""

from django.test import SimpleTestCase, TestCase, override_settings

from fedi.models import FediRemoteActivity, FediReply
from fedi.services.mentions import speaks_to
from notifications.models import Notification
from notifications.tests.harness import AS2, PUBLIC, a_member, a_peer, a_post, deliver

ALICE = "https://example.com/users/alice"
BOB = "https://peer.example/users/bob"


class SpeaksToTests(SimpleTestCase):
    def note(self, **overrides):
        note = {
            "id": "https://peer.example/notes/1",
            "type": "Note",
            "attributedTo": BOB,
            "content": "<p>@alice you were right about Dune.</p>",
            "to": [ALICE],
            "cc": [PUBLIC],
            "tag": [{"type": "Mention", "href": ALICE, "name": "@alice@example.com"}],
        }
        note.update(overrides)
        return note

    def test_a_note_that_names_and_addresses_a_member_speaks_to_them(self):
        self.assertTrue(speaks_to({}, self.note(), ALICE))

    def test_naming_without_addressing_is_talking_about_somebody(self):
        self.assertFalse(speaks_to({}, self.note(to=[], cc=[PUBLIC]), ALICE))

    def test_addressing_without_naming_is_a_post_that_arrived(self):
        self.assertFalse(speaks_to({}, self.note(tag=[]), ALICE))

    def test_the_addressing_may_be_on_the_activity_rather_than_the_note(self):
        note = self.note(to=[], cc=[PUBLIC])
        self.assertTrue(speaks_to({"to": [ALICE]}, note, ALICE))

    def test_a_note_naming_somebody_else_does_not_speak_to_this_member(self):
        self.assertFalse(speaks_to({}, self.note(), "https://example.com/users/bea"))

    def test_a_trailing_slash_is_the_same_account(self):
        self.assertTrue(speaks_to({}, self.note(to=[f"{ALICE}/"]), ALICE))

    def test_a_tag_that_is_not_a_mention_names_nobody(self):
        note = self.note(tag=[{"type": "Hashtag", "href": ALICE, "name": "#alice"}])
        self.assertFalse(speaks_to({}, note, ALICE))

    def test_nothing_of_the_right_shape_is_never_a_mention(self):
        self.assertFalse(speaks_to({}, {}, ALICE))
        self.assertFalse(speaks_to({}, self.note(), ""))
        self.assertFalse(speaks_to({}, self.note(tag=[{"type": "Mention"}]), ALICE))
        self.assertFalse(speaks_to({}, self.note(tag="not a list at all"), ALICE))

    def test_a_lone_tag_written_as_an_object_still_counts(self):
        # Not every server writes ``tag`` as a list when there is one of them.
        note = self.note(tag={"type": "Mention", "href": ALICE})
        self.assertTrue(speaks_to({}, note, ALICE))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class InboundMentionTests(TestCase):
    """Nobody here follows Bob. He can still say something to Alice, and no more."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.bob = a_peer(BOB)

    def a_mention(self, **overrides):
        note = {
            "id": "https://peer.example/notes/1",
            "type": "Note",
            "attributedTo": BOB,
            "url": "https://peer.example/@bob/1",
            "content": "<p>@alice you were right about Dune.</p>",
            "to": [self.alice.fediactor.actor_id],
            "cc": [PUBLIC],
            "tag": [{"type": "Mention", "href": self.alice.fediactor.actor_id}],
            "published": "2026-08-21T09:00:00+00:00",
        }
        note.update(overrides)
        return {
            "@context": [AS2],
            "id": "https://peer.example/activities/1",
            "type": "Create",
            "actor": BOB,
            "to": [self.alice.fediactor.actor_id],
            "cc": [PUBLIC],
            "object": note,
        }

    def test_a_mention_tells_the_member_it_names(self):
        deliver(self.a_mention(), to="alice", signed_by=self.bob)

        row = Notification.objects.get()
        self.assertEqual(row.kind, Notification.MENTION)
        self.assertEqual(row.actor_handle, "@bob@peer.example")
        self.assertEqual(row.subject_text, "@alice you were right about Dune.")
        # The line leads back to where the words actually are.
        self.assertEqual(row.subject_url, "https://peer.example/@bob/1")

    def test_the_note_itself_is_not_kept(self):
        deliver(self.a_mention(), to="alice", signed_by=self.bob)

        # Nobody here follows Bob, so nothing of his is stored — a mention is
        # not a way of writing into this server's tables.
        self.assertFalse(FediRemoteActivity.objects.exists())
        self.assertFalse(FediReply.objects.exists())

    def test_a_note_that_only_arrives_tells_nobody(self):
        deliver(self.a_mention(tag=[]), to="alice", signed_by=self.bob)

        self.assertFalse(Notification.objects.exists())

    def test_the_same_mention_twice_tells_them_once(self):
        deliver(self.a_mention(), to="alice", signed_by=self.bob)
        deliver(self.a_mention(), to="alice", signed_by=self.bob)

        self.assertEqual(Notification.objects.count(), 1)

    def test_an_answer_is_an_answer_and_not_a_mention(self):
        note = a_post(self.alice)
        deliver(
            self.a_mention(inReplyTo=note),
            to="alice",
            signed_by=self.bob,
        )

        self.assertEqual(Notification.objects.get().kind, Notification.REPLY)
