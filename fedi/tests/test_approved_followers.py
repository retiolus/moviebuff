"""A member who approves their followers is asked, and answers each request."""

import json
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.actors.document import actor_document
from fedi.actors.services import accept_follower, create_following, delete_following, turn_away
from fedi.models import (
    FediActivity,
    FediDelivery,
    FediFollower,
    FediFollowing,
    FediInboxActivity,
    FediRemoteActor,
)
from fedi.selectors import approvals_of, follow_panel
from fedi.services.blocks import record_block
from fedi.services.remote_sync import actor_defaults
from fedi.tasks import deliver_activity, process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE, actor_response, resolving_publicly
from fedi.utils import save_activity
from notifications.models import Notification
from notifications.tests.harness import a_member
from users.selectors import accounts_named

BOB = "https://remote.example/users/bob"
FOLLOW_ID = "https://remote.example/users/bob#follows/1"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ARemoteFollowerAsksTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice", approves_followers=True)
        cls.actor = cls.alice.fediactor

    def deliver(self, activity):
        record = FediInboxActivity.objects.create(
            actor=self.actor,
            body=json.dumps(activity),
            headers={"Signature": A_SIGNATURE},
            method="POST",
            path="/inbox",
        )
        with (
            resolving_publicly(),
            patch("fedi.utils.dialling.get") as fetched,
            patch("fedi.tasks.verify_http_signature") as verified,
            patch("fedi.tasks.deliver_activity.delay"),
        ):
            fetched.return_value = actor_response(
                {
                    "id": BOB,
                    "type": "Person",
                    "preferredUsername": "bob",
                    "inbox": "https://remote.example/inbox",
                }
            )
            verified.return_value = ({"id": BOB}, f"{BOB}#main-key")
            process_inbox_activity(record.id)

    def follow(self, follow_id=FOLLOW_ID):
        self.deliver(
            {"type": "Follow", "id": follow_id, "actor": BOB, "object": self.actor.actor_id}
        )

    def answers(self, kind):
        return list(FediActivity.objects.filter(type=kind).values_list("payload", flat=True))

    def test_the_actor_document_says_followers_are_approved(self):
        document = actor_document(self.alice)

        self.assertIs(document["manuallyApprovesFollowers"], True)
        self.assertIn("manuallyApprovesFollowers", document["@context"][2])

    def test_a_follow_waits_for_an_answer(self):
        self.follow()

        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.PENDING)
        self.assertEqual(follower.follow_ap_id, FOLLOW_ID)
        self.assertEqual(self.answers("Accept"), [])
        self.assertTrue(
            Notification.objects.filter(recipient=self.alice, kind=Notification.REQUEST).exists()
        )

    def test_an_account_that_follows_is_one_the_account_search_finds(self):
        # It may never post a thing this server reads, and the search reads the
        # accounts this server knows.
        self.follow()

        self.assertEqual(FediRemoteActor.objects.get(id=BOB).username, "bob")
        self.assertEqual(
            [found["handle"] for found in accounts_named("bob")], ["@bob@remote.example"]
        )

    def test_accepting_sends_the_accept_of_that_follow(self):
        self.follow()

        with patch("fedi.tasks.deliver_activity.delay"):
            self.assertTrue(accept_follower(self.actor, BOB))

        self.assertEqual(FediFollower.objects.get().state, FediFollower.ACCEPTED)
        (accept,) = self.answers("Accept")
        self.assertEqual(accept["object"]["id"], FOLLOW_ID)
        self.assertEqual(accept["to"], [BOB])
        self.assertFalse(Notification.objects.filter(kind=Notification.REQUEST).exists())

    def test_refusing_sends_the_reject_of_that_follow(self):
        self.follow()

        with patch("fedi.tasks.deliver_activity.delay"):
            self.assertTrue(turn_away(self.actor, BOB))

        self.assertEqual(FediFollower.objects.get().state, FediFollower.BLOCKED)
        (reject,) = self.answers("Reject")
        self.assertEqual(reject["object"]["id"], FOLLOW_ID)
        self.assertFalse(Notification.objects.filter(kind=Notification.REQUEST).exists())

    def test_asking_again_after_a_refusal_is_a_new_request(self):
        self.follow()
        with patch("fedi.tasks.deliver_activity.delay"):
            turn_away(self.actor, BOB)

        self.follow("https://remote.example/users/bob#follows/2")

        follower = FediFollower.objects.get()
        self.assertEqual(follower.state, FediFollower.PENDING)
        self.assertEqual(self.answers("Accept"), [])

    def test_a_follower_already_let_in_is_answered_as_before_and_sent_nothing_more(self):
        # Its server asking again: the posts it was handed then are not handed again.
        profile = self.alice.userprofile
        for approves in (True, False):
            with self.subTest(approves=approves):
                profile.approves_followers = approves
                profile.save(update_fields=["approves_followers"])
                FediActivity.objects.filter(type="Accept").delete()
                FediFollower.objects.all().delete()
                FediFollower.objects.create(
                    actor=self.actor,
                    remote_actor_id=BOB,
                    inbox="https://remote.example/inbox",
                    state=FediFollower.ACCEPTED,
                )

                with patch("fedi.tasks.start_reading") as read:
                    self.follow()

                self.assertEqual(FediFollower.objects.get().state, FediFollower.ACCEPTED)
                self.assertEqual(len(self.answers("Accept")), 1)
                read.assert_not_called()
                self.assertFalse(Notification.objects.filter(recipient=self.alice).exists())

    def test_removing_a_follower_sends_them_a_reject(self):
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=BOB,
            inbox="https://remote.example/inbox",
            follow_ap_id=FOLLOW_ID,
            state=FediFollower.ACCEPTED,
        )

        with patch("fedi.tasks.deliver_activity.delay"):
            self.assertTrue(turn_away(self.actor, BOB))

        self.assertEqual(FediFollower.objects.get().state, FediFollower.BLOCKED)
        self.assertEqual(len(self.answers("Reject")), 1)

    def test_a_request_withdrawn_is_no_longer_one_to_answer(self):
        self.follow()

        self.deliver(
            {
                "type": "Undo",
                "id": f"{FOLLOW_ID}/undo",
                "actor": BOB,
                "object": {"type": "Follow", "id": FOLLOW_ID, "actor": BOB},
            }
        )

        self.assertFalse(FediFollower.objects.exists())
        self.assertFalse(Notification.objects.filter(kind=Notification.REQUEST).exists())

    def test_turning_approval_off_lets_everyone_waiting_in(self):
        self.follow()
        self.client.force_login(self.alice)

        with patch("fedi.tasks.deliver_activity.delay"):
            self.client.post(reverse("settings"), {"tab": "federation", "fedi_enabled": "on"})

        self.assertEqual(FediFollower.objects.get().state, FediFollower.ACCEPTED)
        self.assertEqual(len(self.answers("Accept")), 1)

    def test_a_request_is_answered_from_the_notifications(self):
        self.follow()
        self.client.force_login(self.alice)

        page = self.client.get(reverse("notifications"))

        self.assertContains(page, "asked to follow you")
        self.assertContains(page, reverse("answer_follow_request", args=["alice"]))

    def test_a_request_is_accepted_from_the_list_of_requests(self):
        self.follow()
        self.client.force_login(self.alice)

        page = self.client.get(reverse("follow_requests", args=["alice"]))
        with patch("fedi.tasks.deliver_activity.delay"):
            answered = self.client.post(
                reverse("answer_follow_request", args=["alice"]),
                {"actor_id": BOB, "answer": "accept"},
            )

        self.assertContains(page, "@bob@remote.example")
        self.assertRedirects(
            answered, reverse("follow_requests", args=["alice"]), fetch_redirect_response=False
        )
        self.assertEqual(FediFollower.objects.get().state, FediFollower.ACCEPTED)

    def test_a_refusal_pressed_after_the_request_was_let_in_removes_nobody(self):
        self.follow()
        FediFollower.objects.update(state=FediFollower.ACCEPTED)
        self.client.force_login(self.alice)

        with patch("fedi.tasks.deliver_activity.delay") as sent:
            answered = self.client.post(
                reverse("answer_follow_request", args=["alice"]),
                {"actor_id": BOB, "answer": "refuse"},
                follow=True,
            )

        self.assertEqual(FediFollower.objects.get().state, FediFollower.ACCEPTED)
        sent.assert_not_called()
        self.assertContains(answered, "already been answered or withdrawn")

    def test_an_answer_that_is_neither_says_why_and_changes_nothing(self):
        self.follow()
        self.client.force_login(self.alice)

        answered = self.client.post(
            reverse("answer_follow_request", args=["alice"]),
            {"actor_id": BOB, "answer": "maybe"},
            follow=True,
        )

        self.assertEqual(FediFollower.objects.get().state, FediFollower.PENDING)
        self.assertContains(answered, "Select a valid choice.")

    def test_the_requests_are_nobody_else_s_to_see_or_answer(self):
        self.follow()
        carol = a_member("carol")
        self.client.force_login(carol)

        page = self.client.get(reverse("follow_requests", args=["alice"]))
        answered = self.client.post(
            reverse("answer_follow_request", args=["alice"]),
            {"actor_id": BOB, "answer": "accept"},
        )

        self.assertEqual(page.status_code, 404)
        self.assertEqual(answered.status_code, 404)
        self.assertEqual(FediFollower.objects.get().state, FediFollower.PENDING)

    def test_the_list_of_requests_is_named_for_what_it_holds(self):
        self.follow()
        self.client.force_login(self.alice)

        page = self.client.get(reverse("follow_requests", args=["alice"]))

        self.assertContains(
            page, '<h1 class="visually-hidden" id="tab-heading">Requests to follow @alice'
        )
        self.assertContains(page, '<span class="visually-hidden"> @bob@remote.example</span>')

    def test_accepting_hands_the_backlog_to_the_worker(self):
        self.follow()

        with (
            patch("fedi.tasks.deliver_activity.delay"),
            patch("fedi.tasks.backfill_posts.delay") as queued,
            self.captureOnCommitCallbacks(execute=True),
        ):
            accept_follower(self.actor, BOB)

        queued.assert_called_once_with(FediFollower.objects.get().id)

    def accepted(self, **extra):
        return FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=BOB,
            inbox="https://remote.example/inbox",
            state=FediFollower.ACCEPTED,
            **extra,
        )

    def test_what_was_queued_for_a_follower_removed_since_is_not_sent(self):
        follower = self.accepted()
        post = save_activity(
            self.actor,
            "Create",
            {"type": "Create", "object": {"type": "Note", "content": "for my followers"}},
            visibility="followers",
        )
        queued = FediDelivery.objects.create(activity=post, follower=follower)
        with patch("fedi.tasks.deliver_activity.delay"):
            turn_away(self.actor, BOB)

        with patch("fedi.tasks.post_activity") as sent:
            deliver_activity(post.id, follower.id, queued.id)

        sent.assert_not_called()
        queued.refresh_from_db()
        self.assertEqual(queued.status, FediDelivery.FAILED)

    def test_the_reject_still_reaches_them(self):
        follower = self.accepted(follow_ap_id=FOLLOW_ID)
        with patch("fedi.tasks.deliver_activity.delay"):
            turn_away(self.actor, BOB)
        reject = FediActivity.objects.get(type="Reject")

        with patch("fedi.tasks.post_activity") as sent:
            sent.return_value.status_code = 202
            deliver_activity(reject.id, follower.id)

        sent.assert_called_once()

    def test_a_follower_from_before_the_id_was_kept_is_rejected_by_their_follow_s_id(self):
        FediInboxActivity.objects.create(
            actor=self.actor,
            body=json.dumps(
                {"type": "Follow", "id": FOLLOW_ID, "actor": BOB, "object": self.actor.actor_id}
            ),
            headers={},
        )
        self.accepted()

        with patch("fedi.tasks.deliver_activity.delay"):
            turn_away(self.actor, BOB)

        (reject,) = self.answers("Reject")
        self.assertEqual(reject["object"]["id"], FOLLOW_ID)

    def test_a_peer_that_blocks_takes_its_request_with_it(self):
        self.follow()

        record_block(self.actor, BOB)

        self.assertFalse(Notification.objects.filter(kind=Notification.REQUEST).exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AMemberHereAsksTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice", approves_followers=True)
        cls.dave = a_member("dave")

    def test_following_a_member_who_approves_is_asking(self):
        create_following(self.dave.fediactor, self.alice.fediactor.actor_id)

        self.assertEqual(FediFollowing.objects.get().state, FediFollowing.PENDING)
        self.assertEqual(FediFollower.objects.get().state, FediFollower.PENDING)
        self.assertTrue(
            Notification.objects.filter(recipient=self.alice, kind=Notification.REQUEST).exists()
        )

    def test_accepted_both_sides_follow_and_the_asker_is_told(self):
        create_following(self.dave.fediactor, self.alice.fediactor.actor_id)

        accept_follower(self.alice.fediactor, self.dave.fediactor.actor_id)

        self.assertEqual(FediFollowing.objects.get().state, FediFollowing.ACCEPTED)
        self.assertEqual(FediFollower.objects.get().state, FediFollower.ACCEPTED)
        self.assertTrue(
            Notification.objects.filter(recipient=self.dave, kind=Notification.ACCEPT).exists()
        )

    def test_refused_neither_side_keeps_anything(self):
        create_following(self.dave.fediactor, self.alice.fediactor.actor_id)

        turn_away(self.alice.fediactor, self.dave.fediactor.actor_id)

        self.assertFalse(FediFollowing.objects.exists())
        self.assertFalse(FediFollower.objects.exists())

    def test_a_request_taken_back_leaves_nothing_to_answer(self):
        create_following(self.dave.fediactor, self.alice.fediactor.actor_id)

        delete_following(self.dave.fediactor, self.alice.fediactor.actor_id)

        self.assertFalse(Notification.objects.filter(kind=Notification.REQUEST).exists())

    def test_following_without_script_says_a_request_was_sent(self):
        self.client.force_login(self.dave)

        response = self.client.post(reverse("follow_user", args=["alice"]), follow=True)

        self.assertContains(response, "Follow request sent to")
        self.assertNotContains(response, "You now follow")

    def test_taking_it_back_says_it_was_withdrawn(self):
        create_following(self.dave.fediactor, self.alice.fediactor.actor_id)
        self.client.force_login(self.dave)

        response = self.client.post(reverse("unfollow_user", args=["alice"]), follow=True)

        self.assertContains(response, "withdrawn")

    def test_the_button_says_it_asks(self):
        panel = follow_panel(
            self.dave,
            self.alice.fediactor.actor_id,
            follow_url="/f",
            unfollow_url="/u",
            state_url="/s",
        )

        self.assertTrue(panel["approves"])

    def test_a_member_who_does_not_approve_is_followed_at_once(self):
        create_following(self.alice.fediactor, self.dave.fediactor.actor_id)

        self.assertEqual(FediFollowing.objects.get().state, FediFollowing.ACCEPTED)

    def test_a_follower_can_be_sent_away_from_the_list(self):
        create_following(self.dave.fediactor, self.alice.fediactor.actor_id)
        accept_follower(self.alice.fediactor, self.dave.fediactor.actor_id)
        self.client.force_login(self.alice)

        self.client.post(
            reverse("remove_follower", args=["alice"]),
            {"actor_id": self.dave.fediactor.actor_id},
        )

        self.assertFalse(FediFollower.objects.exists())
        self.assertFalse(FediFollowing.objects.exists())


class APeerThatApprovesTests(TestCase):
    @override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
    def test_a_page_of_accounts_is_asked_about_in_two_queries(self):
        here = [a_member(name).fediactor.actor_id for name in ("a", "b", "c")]
        elsewhere = [f"https://remote.example/users/{name}" for name in ("x", "y", "z")]

        with self.assertNumQueries(2):
            approvals_of([*here, *elsewhere])

    def test_a_peer_s_manually_approves_followers_is_stored(self):
        found = actor_defaults(BOB, {"manuallyApprovesFollowers": True}, probe_software=False)

        self.assertIs(found["approves_followers"], True)

    @override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
    def test_following_it_is_asking(self):
        FediRemoteActor.objects.create(
            id=BOB, username="bob", host="remote.example", approves_followers=True
        )
        viewer = a_member("dave")

        panel = follow_panel(viewer, BOB, follow_url="/f", unfollow_url="/u", state_url="/s")

        self.assertTrue(panel["approves"])
