"""A line must not outlive what it is about, and only its own author may end it."""

from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.services.reactions import put_reaction, take_reaction
from fedi.services.replies import post_reply, withdraw_reply
from notifications.models import Notification
from notifications.services import forget_actor, forget_post, mentioned, reacted, remote_brief

from .harness import AS2, PUBLIC, a_member, a_peer, a_post, deliver

BOB = "https://peer.example/users/bob"
CAROL = "https://third.example/users/carol"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ForgettingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.bea = a_member("bea")
        cls.note = a_post(cls.alice)
        cls.bob = a_peer(BOB)

    def test_taking_a_like_back_takes_the_line_with_it(self):
        put_reaction(self.bea.fediactor, "Like", self.note)
        take_reaction(self.bea.fediactor, "Like", self.note)

        self.assertFalse(Notification.objects.exists())

    def test_a_peer_undoing_a_like_takes_the_line_with_it(self):
        like = {
            "@context": [AS2],
            "id": "https://peer.example/likes/1",
            "type": "Like",
            "actor": BOB,
            "object": self.note,
        }
        deliver(like, to="alice", signed_by=self.bob)
        self.assertEqual(Notification.objects.count(), 1)

        deliver(
            {
                "@context": [AS2],
                "id": "https://peer.example/undo/1",
                "type": "Undo",
                "actor": BOB,
                "object": like,
            },
            to="alice",
            signed_by=self.bob,
        )

        self.assertFalse(Notification.objects.exists())

    def test_withdrawing_an_answer_takes_the_line_with_it(self):
        answer = post_reply(self.bea.fediactor, self.note, "Loved it too.")
        self.assertEqual(Notification.objects.count(), 1)

        withdraw_reply(self.bea.fediactor, answer)

        self.assertFalse(Notification.objects.exists())

    def test_a_like_on_a_withdrawn_answer_is_forgotten_too(self):
        answer = post_reply(self.bea.fediactor, self.note, "Loved it too.")
        # An answer is a post and can be liked as one.
        reacted("Like", answer.ap_id, remote_brief(self.bob), ap_id="https://peer.example/likes/9")
        self.assertEqual(Notification.objects.filter(kind=Notification.LIKE).count(), 1)

        withdraw_reply(self.bea.fediactor, answer)

        self.assertFalse(Notification.objects.exists())

    def test_deleting_a_post_takes_every_line_about_it(self):
        put_reaction(self.bea.fediactor, "Like", self.note)
        post_reply(self.bea.fediactor, self.note, "Loved it too.")
        self.assertEqual(Notification.objects.count(), 2)

        self.client.force_login(self.alice)
        self.client.post(reverse("delete_activity", args=["alice"]), {"note_id": self.note})

        self.assertFalse(Notification.objects.exists())

    def test_a_member_cannot_take_down_somebody_elses_lines_from_the_menu(self):
        put_reaction(self.bea.fediactor, "Like", self.note)
        self.client.force_login(self.bea)

        self.client.post(reverse("delete_activity", args=["bea"]), {"note_id": self.note})

        self.assertTrue(Notification.objects.filter(recipient=self.alice).exists())

    def test_a_line_goes_however_the_post_and_its_author_are_spelled(self):
        theirs = {
            "id": "https://peer.example/notes/6/",
            "type": "Note",
            "attributedTo": BOB,
            "content": "<p>@alice look</p>",
            "to": [self.alice.fediactor.actor_id],
            "tag": [{"type": "Mention", "href": self.alice.fediactor.actor_id}],
        }
        mentioned(self.alice, remote_brief(self.bob), theirs)

        forget_post("https://peer.example/notes/6", by=f"{BOB}/")

        self.assertFalse(Notification.objects.exists())

    def test_every_line_of_a_gone_account_goes_however_it_is_spelled(self):
        put_reaction(self.bea.fediactor, "Like", self.note)
        mentioned(
            self.alice,
            remote_brief(self.bob),
            {"id": "https://peer.example/notes/8", "type": "Note", "attributedTo": BOB},
        )

        forget_actor(f"{BOB}/")

        self.assertEqual(Notification.objects.get().kind, Notification.LIKE)

    def test_a_peer_cannot_delete_what_somebody_else_raised(self):
        theirs = {
            "id": "https://peer.example/notes/5",
            "type": "Note",
            "attributedTo": BOB,
            "content": "<p>@alice have you seen this?</p>",
            "to": [self.alice.fediactor.actor_id],
            "tag": [{"type": "Mention", "href": self.alice.fediactor.actor_id}],
        }
        mentioned(self.alice, remote_brief(self.bob), theirs)
        self.assertEqual(Notification.objects.count(), 1)

        # Being able to sign says who is speaking, not what they may take down.
        deliver(
            {
                "@context": [AS2],
                "id": "https://third.example/deletes/1",
                "type": "Delete",
                "actor": CAROL,
                "object": "https://peer.example/notes/5",
                "to": [PUBLIC],
            },
            to="alice",
            signed_by=a_peer(CAROL, username="carol", name="Carol"),
        )

        self.assertEqual(Notification.objects.count(), 1)

    def test_the_author_of_a_note_may_take_its_line_down(self):
        theirs = {
            "id": "https://peer.example/notes/5",
            "type": "Note",
            "attributedTo": BOB,
            "content": "<p>@alice have you seen this?</p>",
            "to": [self.alice.fediactor.actor_id],
            "tag": [{"type": "Mention", "href": self.alice.fediactor.actor_id}],
        }
        mentioned(self.alice, remote_brief(self.bob), theirs)

        deliver(
            {
                "@context": [AS2],
                "id": "https://peer.example/deletes/1",
                "type": "Delete",
                "actor": BOB,
                "object": "https://peer.example/notes/5",
                "to": [PUBLIC],
            },
            to="alice",
            signed_by=self.bob,
        )

        self.assertFalse(Notification.objects.exists())

    def test_an_account_that_is_gone_leaves_nothing_behind(self):
        from fedi.services.profiles import forget_remote_actor

        reacted("Like", self.note, remote_brief(self.bob), ap_id="https://peer.example/likes/1")
        self.assertEqual(Notification.objects.count(), 1)

        forget_remote_actor(BOB)

        self.assertFalse(Notification.objects.exists())


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class HostileAddressTests(TestCase):
    """The one address on a line that a stranger's server gets to write."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.bob = remote_brief(a_peer(BOB))

    def a_note(self, **overrides):
        note = {
            "id": "https://peer.example/notes/5",
            "type": "Note",
            "content": "<p>@alice look</p>",
        }
        note.update(overrides)
        return note

    def test_a_script_url_is_not_offered_as_a_link(self):
        row = mentioned(self.alice, self.bob, self.a_note(url="javascript:alert(1)"))

        # Refused rather than kept: the line still stands, and leads nowhere.
        self.assertEqual(row.subject_url, "")

    def test_a_protocol_relative_address_is_not_a_path_of_ours(self):
        row = mentioned(self.alice, self.bob, self.a_note(url="//evil.example/x"))

        self.assertEqual(row.subject_url, "")

    def test_an_ordinary_address_is_kept(self):
        row = mentioned(self.alice, self.bob, self.a_note(url="https://peer.example/@bob/5"))

        self.assertEqual(row.subject_url, "https://peer.example/@bob/5")

    def test_a_note_whose_id_is_not_even_a_string_raises_nothing(self):
        self.assertIsNone(mentioned(self.alice, self.bob, self.a_note(id=42)))

    def test_a_picture_from_a_scheme_we_do_not_serve_is_dropped(self):
        peer = a_peer(BOB)
        peer["icon"] = {"type": "Image", "url": "javascript:alert(1)"}

        row = mentioned(self.alice, remote_brief(peer), self.a_note())

        self.assertEqual(row.actor_avatar_url, "")

    def test_a_peer_that_serves_nonsense_for_a_name_does_not_stop_the_line(self):
        nonsense = {"id": BOB, "preferredUsername": "bob", "name": 42, "icon": ["nope"]}

        row = mentioned(self.alice, remote_brief(nonsense), self.a_note())

        self.assertIsNotNone(row)
        self.assertEqual(row.actor_name, "bob")
        self.assertEqual(row.actor_avatar_url, "")

    def test_a_peer_whose_own_address_is_not_text_names_nobody(self):
        nonsense = {"id": 42, "preferredUsername": "bob"}

        self.assertIsNone(mentioned(self.alice, remote_brief(nonsense), self.a_note()))
