"""An answer is a public post: it says so, and it goes where a public post goes."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.audience import AS_PUBLIC
from fedi.models import FediActivity, FediDelivery, FediFollower, FediRemoteActor, FediReply
from fedi.services.replies import addressed_by, mentions_for, post_reply, withdraw_reply
from fedi.utils import absolute_url

CAROL = "https://remote.example/users/carol"
DAVE = "https://other.example/users/dave"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReplyAddressingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        FediRemoteActor.objects.create(
            id=CAROL, username="carol", host="remote.example", display_name="Carol"
        )
        FediRemoteActor.objects.create(
            id=DAVE, username="dave", host="other.example", display_name="Dave"
        )
        cls.note_id = absolute_url("/notes/11111111-1111-1111-1111-111111111111")
        # A post of Carol's that reached this server, which is what a member
        # here would be answering.
        cls.thread = FediActivity.objects.create(
            actor=cls.actor,
            ap_id=absolute_url("/activities/22222222-2222-2222-2222-222222222222"),
            type="Create",
            payload={
                "type": "Create",
                "object": {
                    "id": cls.note_id,
                    "type": "Note",
                    "attributedTo": CAROL,
                    "content": "Watched Heat.",
                },
            },
        )

    def setUp(self):
        self.sent = patch("fedi.tasks.send_to_actor.delay").start()
        patch("fedi.tasks.deliver_activity.delay").start()
        self.addCleanup(patch.stopall)

    def follower(self, actor_id=CAROL):
        """Give the account one accepted follower, on another server."""
        return FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=actor_id,
            inbox=f"{actor_id}/inbox",
            state=FediFollower.ACCEPTED,
        )

    def targets(self):
        """Return the actor ids anything was queued for delivery to."""
        return {call.args[1] for call in self.sent.call_args_list}

    def dave_answered_first(self):
        return FediReply.objects.create(
            parent=self.thread,
            parent_note_id=self.note_id,
            ap_id=f"{DAVE}/notes/1",
            author_actor_id=DAVE,
            author_username="dave",
            content_html="<p>Agreed.</p>",
            published=timezone.now(),
            depth=1,
            raw={"id": f"{DAVE}/notes/1", "type": "Note", "attributedTo": DAVE},
        )

    def test_answering_a_post_addresses_whoever_wrote_it(self):
        reply = post_reply(self.actor, self.note_id, "Good call.")

        self.assertIn(CAROL, reply.raw["cc"])
        self.assertEqual(self.targets(), {CAROL})

    def test_an_answer_is_addressed_the_way_a_public_post_is(self):
        # Public in ``to``, everyone it is for in ``cc``. The other way round —
        # the person answered in ``to`` — is what Mastodon reads as unlisted,
        # and an unlisted answer is one no third server ever shows.
        reply = post_reply(self.actor, self.note_id, "Good call.")

        self.assertEqual(reply.raw["to"], [AS_PUBLIC])
        self.assertIn(self.actor.followers_url, reply.raw["cc"])
        self.assertEqual(reply.raw["cc"][0], self.actor.followers_url)

    def test_an_answer_is_delivered_to_the_followers_it_names(self):
        follower = self.follower(DAVE)

        post_reply(self.actor, self.note_id, "Good call.")

        published = FediActivity.objects.filter(type="Create").exclude(id=self.thread.id).get()
        self.assertTrue(FediDelivery.objects.filter(activity=published, follower=follower).exists())

    def test_a_follower_who_is_answered_is_not_sent_it_twice(self):
        # Carol wrote the post and follows the account: the fanout reaches her
        # inbox, and a second send to the same inbox is the same words again.
        self.follower(CAROL)

        post_reply(self.actor, self.note_id, "Good call.")

        self.assertEqual(self.targets(), set())

    def test_the_followers_collection_is_never_a_delivery_target(self):
        # It is named in ``cc`` and it is a collection, not an inbox.
        self.follower(DAVE)

        reply = post_reply(self.actor, self.note_id, "Good call.")
        withdraw_reply(self.actor, reply)

        self.assertNotIn(self.actor.followers_url, self.targets())

    def test_answering_an_answer_reaches_the_person_who_wrote_it(self):
        answered = self.dave_answered_first()

        reply = post_reply(self.actor, self.note_id, "True.", parent_reply=answered)

        # Dave wrote what is being answered; Carol owns the thread it hangs
        # from. Only Carol used to hear about it at all.
        self.assertIn(DAVE, reply.raw["cc"])
        self.assertIn(CAROL, reply.raw["cc"])
        self.assertEqual(reply.raw["inReplyTo"], answered.ap_id)
        self.assertEqual(self.targets(), {DAVE, CAROL})

    def test_one_kept_to_a_few_names_the_thread_s_owner_only_if_the_answered_words_did(self):
        answered = self.dave_answered_first()

        reply = post_reply(
            self.actor, self.note_id, "Psst.", parent_reply=answered, visibility="direct"
        )

        self.assertEqual(reply.raw["to"], [DAVE])
        self.assertEqual(self.targets(), {DAVE})

    def test_and_names_them_when_it_did(self):
        answered = self.dave_answered_first()
        answered.raw = {**answered.raw, "to": [CAROL]}
        answered.save(update_fields=["raw"])

        reply = post_reply(
            self.actor, self.note_id, "Psst.", parent_reply=answered, visibility="direct"
        )

        self.assertEqual(reply.raw["to"], [DAVE, CAROL])

    def test_going_on_from_one_s_own_answer_talks_to_whoever_it_named(self):
        answered = self.dave_answered_first()
        mine = post_reply(
            self.actor, self.note_id, "Psst.", parent_reply=answered, visibility="direct"
        )
        self.sent.reset_mock()

        more = post_reply(self.actor, self.note_id, "And another thing.", parent_reply=mine)

        self.assertEqual(more.raw["to"], [DAVE])
        self.assertEqual(self.targets(), {DAVE})

    def test_an_answer_carries_the_mention_that_makes_it_a_notification(self):
        answered = self.dave_answered_first()

        reply = post_reply(self.actor, self.note_id, "True.", parent_reply=answered)

        tags = {tag["href"]: tag for tag in reply.raw["tag"]}
        self.assertEqual(set(tags), {DAVE, CAROL})
        self.assertEqual(tags[DAVE]["type"], "Mention")
        self.assertEqual(tags[DAVE]["name"], "@dave@other.example")
        self.assertEqual(tags[CAROL]["name"], "@carol@remote.example")

    def test_a_mention_falls_back_to_the_name_in_the_address(self):
        unknown = "https://elsewhere.example/users/erin"

        self.assertEqual(
            mentions_for([unknown]),
            [{"type": "Mention", "href": unknown, "name": "@erin@elsewhere.example"}],
        )

    def test_the_activity_and_the_note_name_the_same_people(self):
        answered = self.dave_answered_first()

        post_reply(self.actor, self.note_id, "True.", parent_reply=answered)

        published = FediActivity.objects.filter(type="Create").exclude(id=self.thread.id).get()
        self.assertEqual(published.payload["to"], published.payload["object"]["to"])
        self.assertEqual(published.payload["cc"], published.payload["object"]["cc"])
        self.assertIn(DAVE, published.payload["cc"])
        self.assertIn(CAROL, published.payload["cc"])

    def test_a_chosen_name_is_what_the_answer_is_signed_with(self):
        profile = self.user.userprofile
        profile.display_name = "Alice B."
        profile.save(update_fields=["display_name"])

        reply = post_reply(self.actor, self.note_id, "Good call.")

        self.assertEqual(reply.author_display_name, "Alice B.")

    def test_taking_an_answer_back_tells_everyone_it_was_sent_to(self):
        answered = self.dave_answered_first()
        reply = post_reply(self.actor, self.note_id, "True.", parent_reply=answered)
        self.sent.reset_mock()

        self.assertTrue(withdraw_reply(self.actor, reply))

        # Both of them were told about the answer, so both are told it is gone.
        self.assertEqual(self.targets(), {DAVE, CAROL})

    def test_taking_an_answer_back_is_said_as_publicly_as_the_answer_was(self):
        reply = post_reply(self.actor, self.note_id, "Good call.")

        self.assertTrue(withdraw_reply(self.actor, reply))

        notice = FediActivity.objects.filter(type="Delete").get()
        self.assertEqual(notice.payload["to"], [AS_PUBLIC])
        self.assertIn(self.actor.followers_url, notice.payload["cc"])
        self.assertIn(CAROL, notice.payload["cc"])

    def test_the_followers_shown_an_answer_are_told_it_is_gone(self):
        follower = self.follower(DAVE)
        reply = post_reply(self.actor, self.note_id, "Good call.")

        self.assertTrue(withdraw_reply(self.actor, reply))

        notice = FediActivity.objects.filter(type="Delete").get()
        self.assertTrue(FediDelivery.objects.filter(activity=notice, follower=follower).exists())

    def test_who_a_note_names_ignores_public_and_repeats(self):
        named = addressed_by({"to": [CAROL, AS_PUBLIC], "cc": [CAROL, DAVE]})

        self.assertEqual(named, [CAROL, DAVE])
