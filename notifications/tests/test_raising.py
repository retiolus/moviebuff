"""Each of the six moments, by both roads: a peer's delivery and a member's tap."""

from importlib import import_module
from unittest.mock import patch

from django.apps import apps as django_apps
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.actors.services import create_following
from fedi.models import FediFollowing, FediReply
from fedi.services.reactions import put_reaction
from fedi.services.replies import ingest_reply, post_reply
from notifications.models import Notification

from .harness import AS2, PUBLIC, a_member, a_peer, a_post, deliver

BOB = "https://peer.example/users/bob"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class LocalMomentsTests(TestCase):
    """Two accounts on this server. Nothing between them ever reaches the wire."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.bea = a_member("bea")
        cls.note = a_post(cls.alice)

    def test_a_member_liking_another_members_post_tells_them(self):
        put_reaction(self.bea.fediactor, "Like", self.note)

        row = Notification.objects.get(recipient=self.alice)
        self.assertEqual(row.kind, Notification.LIKE)
        self.assertEqual(row.actor_id, self.bea.fediactor.actor_id)
        self.assertEqual(row.object_id, self.note)
        # Read off the note's own tag, so naming it costs no lookup.
        self.assertEqual(row.subject_text, "Dune (2021)")

    def test_liking_your_own_post_tells_nobody(self):
        put_reaction(self.alice.fediactor, "Like", self.note)

        self.assertFalse(Notification.objects.exists())

    def test_sharing_a_post_says_so_as_a_share(self):
        put_reaction(self.bea.fediactor, "Announce", self.note)

        self.assertEqual(Notification.objects.get().kind, Notification.BOOST)

    def test_following_a_member_tells_them(self):
        create_following(self.bea.fediactor, self.alice.fediactor.actor_id)

        row = Notification.objects.get(recipient=self.alice)
        self.assertEqual(row.kind, Notification.FOLLOW)
        self.assertEqual(row.actor_id, self.bea.fediactor.actor_id)

    def test_following_again_after_unfollowing_does_not_tell_them_twice(self):
        create_following(self.bea.fediactor, self.alice.fediactor.actor_id)
        FediFollowing.objects.all().delete()
        create_following(self.bea.fediactor, self.alice.fediactor.actor_id)

        self.assertEqual(Notification.objects.count(), 1)

    def test_answering_a_post_tells_whoever_wrote_it(self):
        post_reply(self.bea.fediactor, self.note, "Loved it too.")

        row = Notification.objects.get(recipient=self.alice)
        self.assertEqual(row.kind, Notification.REPLY)
        self.assertEqual(row.object_id, self.note)
        self.assertIn("Loved it too.", row.subject_text)

    def test_answering_an_answer_tells_both_the_answered_and_the_thread(self):
        answer = post_reply(self.bea.fediactor, self.note, "Loved it too.")
        carla = a_member("carla")
        Notification.objects.all().delete()

        post_reply(carla.fediactor, self.note, "So did I.", parent_reply=answer)

        told = {row.recipient_id: row for row in Notification.objects.all()}
        self.assertEqual(set(told), {self.alice.id, self.bea.id})
        # Each is told about their own thing: Bea about her answer, Alice about
        # the post the whole conversation hangs under.
        self.assertEqual(told[self.bea.id].object_id, answer.ap_id)
        self.assertEqual(told[self.alice.id].object_id, self.note)

    def test_answering_your_own_post_tells_nobody(self):
        post_reply(self.alice.fediactor, self.note, "One more thing.")

        self.assertFalse(Notification.objects.exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class InboundMomentsTests(TestCase):
    """A peer's server, speaking through the inbox."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.note = a_post(cls.alice)
        cls.bob = a_peer(BOB)

    def test_a_peers_like_on_our_post_tells_us(self):
        deliver(
            {
                "@context": [AS2],
                "id": "https://peer.example/likes/1",
                "type": "Like",
                "actor": BOB,
                "object": self.note,
            },
            to="alice",
            signed_by=self.bob,
        )

        row = Notification.objects.get()
        self.assertEqual(row.kind, Notification.LIKE)
        self.assertEqual(row.recipient_id, self.alice.id)
        self.assertEqual(row.actor_handle, "@bob@peer.example")
        self.assertEqual(row.actor_avatar_url, "https://peer.example/avatars/bob.png")

    def test_a_like_on_a_post_that_is_not_ours_tells_nobody(self):
        deliver(
            {
                "@context": [AS2],
                "id": "https://peer.example/likes/2",
                "type": "Like",
                "actor": BOB,
                "object": "https://third.example/notes/9",
            },
            to="alice",
            signed_by=self.bob,
        )

        self.assertFalse(Notification.objects.exists())

    def test_a_peer_following_us_tells_us(self):
        with patch("fedi.tasks.fetch_actor", return_value=self.bob):
            deliver(
                {
                    "@context": [AS2],
                    "id": "https://peer.example/follows/1",
                    "type": "Follow",
                    "actor": BOB,
                    "object": self.alice.fediactor.actor_id,
                },
                to="alice",
                signed_by=self.bob,
            )

        row = Notification.objects.get()
        self.assertEqual(row.kind, Notification.FOLLOW)
        self.assertEqual(row.actor_name, "Bob")

    def a_follow_from(self, document):
        with patch("fedi.tasks.fetch_actor", return_value=document):
            deliver(
                {
                    "@context": [AS2],
                    "id": "https://peer.example/follows/1",
                    "type": "Follow",
                    "actor": BOB,
                    "object": self.alice.fediactor.actor_id,
                },
                to="alice",
                signed_by=document,
            )

    def test_a_follow_from_a_name_no_address_can_hold_leaves_the_page_up(self):
        self.a_follow_from(a_peer(BOB, username="a/b", name="Mallory"))

        row = Notification.objects.get()
        self.assertEqual((row.actor_name, row.actor_handle, row.actor_url), ("Mallory", "", ""))
        self.client.force_login(self.alice)
        response = self.client.get(reverse("notifications"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Mallory")
        self.assertNotContains(response, "follow-panel")
        self.alice.userprofile.refresh_from_db()
        self.assertIsNotNone(self.alice.userprofile.notifications_seen_at)

    def test_a_follow_from_a_name_no_address_can_hold_and_no_other_still_names_one(self):
        self.a_follow_from(a_peer(BOB, username="a/b", name=""))

        self.assertEqual(Notification.objects.get().actor_name, "a/b")

    def test_an_accept_of_our_request_tells_us(self):
        FediFollowing.objects.create(
            actor=self.alice.fediactor,
            remote_actor_id=BOB,
            state=FediFollowing.PENDING,
            follow_ap_id="https://example.com/users/alice/follows/1",
        )

        deliver(
            {
                "@context": [AS2],
                "id": "https://peer.example/accepts/1",
                "type": "Accept",
                "actor": BOB,
                "object": {
                    "type": "Follow",
                    "id": "https://example.com/users/alice/follows/1",
                    "actor": self.alice.fediactor.actor_id,
                    "object": BOB,
                },
            },
            to="alice",
            signed_by=self.bob,
        )

        self.assertEqual(Notification.objects.get().kind, Notification.ACCEPT)

    def test_a_peers_answer_tells_us(self):
        ingest_reply(
            {
                "id": "https://peer.example/notes/1",
                "type": "Note",
                "attributedTo": BOB,
                "inReplyTo": self.note,
                "content": "<p>Agreed, it&#x27;s &lt;fine&gt; &amp;amp; good.</p><p>Really.</p>",
                "published": "2026-08-21T09:00:00+00:00",
                "to": [PUBLIC],
            },
            author=self.bob,
        )

        row = Notification.objects.get()
        self.assertEqual(row.kind, Notification.REPLY)
        # The words, not the markup they arrived in: each entity read once, as a
        # reader saw it, for a page to escape once and a push to show as it is.
        self.assertEqual(row.subject_text, "Agreed, it's <fine> &amp; good. Really.")

    def test_an_edited_answer_does_not_tell_us_twice(self):
        note = {
            "id": "https://peer.example/notes/1",
            "type": "Note",
            "attributedTo": BOB,
            "inReplyTo": self.note,
            "content": "<p>Agreed.</p>",
            "published": "2026-08-21T09:00:00+00:00",
            "to": [PUBLIC],
        }
        ingest_reply(note, author=self.bob)
        ingest_reply(dict(note, content="<p>Agreed, mostly.</p>"), author=self.bob)

        self.assertEqual(Notification.objects.count(), 1)
        self.assertEqual(FediReply.objects.get().edit_count, 1)


class StoredWordsTests(TestCase):
    def test_words_kept_with_their_entities_are_read_once(self):
        migration = import_module("notifications.migrations.0006_read_entities_in_excerpts")
        alice = a_member("alice")
        kept = {
            "reply-1": (Notification.REPLY, "It&#x27;s &lt;fine&gt; &amp;amp; good."),
            "mention-1": (Notification.MENTION, "@alice look &amp; see"),
            "like-1": (Notification.LIKE, "AT&amp;T Story"),
        }
        for ap_id, (kind, text) in kept.items():
            Notification.objects.create(
                recipient=alice,
                kind=kind,
                ap_id=ap_id,
                subject_text=text,
                group_key=ap_id,
                group_opened_at=timezone.now(),
            )

        migration.read_entities(django_apps, None)

        read = dict(Notification.objects.values_list("ap_id", "subject_text"))
        self.assertEqual(read["reply-1"], "It's <fine> &amp; good.")
        self.assertEqual(read["mention-1"], "@alice look & see")
        # A title is kept as it came: only the words of an answer were stored escaped.
        self.assertEqual(read["like-1"], "AT&amp;T Story")
