"""A peer naming a member in something that answers nothing we hold."""

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from fedi.models import FediBlocking, FediRemoteActivity, FediRemoteReview, FediReply
from fedi.services.mentions import speaks_to
from movies.models import Movie
from notifications.models import Notification
from notifications.push import where_it_leads
from notifications.selectors import group_stream, lines_for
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
        # A peer's ``review`` is not what the spam screen read: the line quotes ``content``.
        deliver(
            self.a_mention(review="Cheap pills at spam.example"), to="alice", signed_by=self.bob
        )

        row = Notification.objects.get()
        self.assertEqual(row.kind, Notification.MENTION)
        self.assertEqual(row.actor_handle, "@bob@peer.example")
        self.assertEqual(row.subject_text, "@alice you were right about Dune.")
        self.assertEqual(row.subject_url, "https://peer.example/@bob/1")

    def test_an_answer_naming_another_member_tells_them_once_and_is_no_edit(self):
        bea = a_member("bea")
        post = a_post(self.alice)
        named = [self.alice.fediactor.actor_id, bea.fediactor.actor_id]
        # NeoDB and Takahē end their ids with a slash.
        for note_id in ("https://peer.example/notes/1", "https://peer.example/notes/2/"):
            with self.subTest(note_id=note_id):
                Notification.objects.all().delete()
                answer = self.a_mention(
                    id=note_id,
                    inReplyTo=post,
                    to=named,
                    tag=[{"type": "Mention", "href": address} for address in named],
                )
                answer["to"] = named

                for member in ("alice", "bea"):
                    deliver(answer, to=member, signed_by=self.bob)

                self.assertEqual(
                    sorted(Notification.objects.values_list("recipient__username", "kind")),
                    [("alice", Notification.REPLY), ("bea", Notification.MENTION)],
                )
                self.assertEqual(FediReply.objects.get(ap_id=note_id.rstrip("/")).edit_count, 0)

    def test_a_withdrawn_answer_delivered_again_tells_nobody(self):
        bea = a_member("bea")
        named = [self.alice.fediactor.actor_id, bea.fediactor.actor_id]
        answer = self.a_mention(
            inReplyTo=a_post(self.alice),
            to=named,
            tag=[{"type": "Mention", "href": address} for address in named],
        )
        answer["to"] = named
        deliver(answer, to="alice", signed_by=self.bob)
        withdrawal = {
            "@context": [AS2],
            "id": "https://peer.example/activities/1#delete",
            "type": "Delete",
            "actor": BOB,
            "to": named,
            "object": answer["object"]["id"],
        }
        deliver(withdrawal, to="alice", signed_by=self.bob)

        deliver(answer, to="bea", signed_by=self.bob)
        edit = {**answer, "id": f"{answer['id']}#edit", "type": "Update"}
        edit["object"] = {**answer["object"], "content": "<p>@bea edited</p>"}
        deliver(edit, to="bea", signed_by=self.bob)

        self.assertFalse(Notification.objects.exists())
        self.assertIsNotNone(FediReply.objects.get().deleted_at)

    def test_the_note_is_kept_and_opened_here_by_whoever_it_names(self):
        private = self.a_mention(cc=[])
        private["cc"] = []
        deliver(private, to="alice", signed_by=self.bob)

        kept = FediRemoteActivity.objects.get()
        self.assertFalse(FediReply.objects.exists())
        page = reverse("remote_note", args=[kept.pk])
        row = Notification.objects.get()
        (line,) = lines_for(list(group_stream(self.alice)), self.alice)
        self.assertEqual(line["preview"]["href"], page)
        self.assertEqual(where_it_leads(row), f"https://example.com{page}")

        self.client.force_login(self.alice)
        self.assertContains(self.client.get(page), "you were right about Dune")
        self.client.force_login(a_member("eve"))
        self.assertEqual(self.client.get(page).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(page).status_code, 404)

    def test_a_kept_mention_is_put_on_no_page_anybody_else_reads(self):
        Movie.objects.create(tmdb_id=438631, title="Dune", overview="")
        deliver(
            self.a_mention(
                movie={"tmdb_id": 438631},
                tag=[
                    {"type": "Mention", "href": self.alice.fediactor.actor_id},
                    {"type": "Hashtag", "name": "#dune", "href": "https://peer.example/tags/dune"},
                ],
            ),
            to="alice",
            signed_by=self.bob,
        )

        kept = FediRemoteActivity.objects.get()
        self.assertFalse(kept.about_a_title or kept.listed or kept.hashtags)
        self.assertFalse(FediRemoteReview.objects.exists())
        self.assertNotContains(self.client.get(reverse("network_timeline")), "right about Dune")

    def test_an_account_the_member_blocked_is_not_kept(self):
        FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=BOB)
        deliver(self.a_mention(), to="alice", signed_by=self.bob)

        self.assertFalse(Notification.objects.exists())
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_an_edit_of_a_kept_mention_is_kept_even_once_it_names_nobody(self):
        deliver(self.a_mention(), to="alice", signed_by=self.bob)
        edit = self.a_mention(content="<p>never mind</p>", tag=[])
        edit.update(id="https://peer.example/activities/2", type="Update")
        deliver(edit, to="alice", signed_by=self.bob)

        first = FediRemoteActivity.objects.get(type="Create")
        self.client.force_login(self.alice)
        self.assertContains(self.client.get(reverse("remote_note", args=[first.pk])), "never mind")

    def test_an_address_nothing_can_read_leaves_the_line_at_its_origin(self):
        deliver(self.a_mention(id="https://[x/1"), to="alice", signed_by=self.bob)

        row = Notification.objects.get()
        (line,) = lines_for(list(group_stream(self.alice)), self.alice)
        self.assertEqual(line["preview"]["href"], "https://peer.example/@bob/1")
        self.assertEqual(where_it_leads(row), "https://peer.example/@bob/1")
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(reverse("notifications")).status_code, 200)

    def test_a_note_that_only_arrives_tells_nobody_and_is_not_kept(self):
        deliver(self.a_mention(tag=[]), to="alice", signed_by=self.bob)

        self.assertFalse(Notification.objects.exists())
        self.assertFalse(FediRemoteActivity.objects.exists())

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
