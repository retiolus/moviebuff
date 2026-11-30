"""Both ends of a follow have to survive what other servers actually send."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings

from fedi.models import FediFollower, FediFollowing
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.views import inbox

AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class InboundFollowLifecycleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.remote_actor = "https://remote.example/users/bob"

    def _deliver(self, activity):
        req = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature") as verify,
            patch("fedi.views.process_inbox_activity.delay") as queued,
        ):
            verify.return_value = (
                {"id": self.remote_actor},
                f"{self.remote_actor}#main-key",
            )
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(req, "alice")

    def test_a_reject_clears_the_pending_request(self):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=self.remote_actor,
            state=FediFollowing.PENDING,
            follow_ap_id="https://example.com/users/alice/follows/1",
        )

        resp = self._deliver(
            {
                "type": "Reject",
                "id": "https://remote.example/rejects/1",
                "actor": self.remote_actor,
                "object": {
                    "type": "Follow",
                    "id": "https://example.com/users/alice/follows/1",
                    "actor": self.actor.actor_id,
                    "object": self.remote_actor,
                },
            }
        )

        self.assertEqual(resp.status_code, 202)
        self.assertFalse(FediFollowing.objects.exists())

    def test_a_reject_for_an_unknown_request_is_harmless(self):
        resp = self._deliver(
            {
                "type": "Reject",
                "id": "https://remote.example/rejects/2",
                "actor": self.remote_actor,
                "object": "https://example.com/users/alice/follows/gone",
            }
        )
        self.assertEqual(resp.status_code, 202)

    def test_an_undo_of_a_follow_removes_the_follower(self):
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=self.remote_actor,
            inbox="https://remote.example/inbox",
            state=FediFollower.ACCEPTED,
        )

        resp = self._deliver(
            {
                "type": "Undo",
                "id": "https://remote.example/undo/1",
                "actor": self.remote_actor,
                "object": {
                    "type": "Follow",
                    "id": "https://remote.example/follows/1",
                    "actor": self.remote_actor,
                    "object": self.actor.actor_id,
                },
            }
        )

        self.assertEqual(resp.status_code, 202)
        self.assertFalse(FediFollower.objects.exists())

    def test_an_undo_of_something_else_leaves_the_follower_alone(self):
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=self.remote_actor,
            inbox="https://remote.example/inbox",
            state=FediFollower.ACCEPTED,
        )

        self._deliver(
            {
                "type": "Undo",
                "id": "https://remote.example/undo/2",
                "actor": self.remote_actor,
                "object": {
                    "type": "Like",
                    "id": "https://remote.example/likes/1",
                    "actor": self.remote_actor,
                    "object": "https://example.com/notes/1",
                },
            }
        )

        self.assertTrue(FediFollower.objects.filter(state=FediFollower.ACCEPTED).exists())

    def test_an_accept_settles_the_request(self):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=self.remote_actor,
            state=FediFollowing.PENDING,
            follow_ap_id="https://example.com/users/alice/follows/1",
        )

        self._deliver(
            {
                "type": "Accept",
                "id": "https://remote.example/accepts/1",
                "actor": self.remote_actor,
                "object": {
                    "type": "Follow",
                    "id": "https://example.com/users/alice/follows/1",
                    "actor": self.actor.actor_id,
                    "object": self.remote_actor,
                },
            }
        )

        following = FediFollowing.objects.get()
        self.assertEqual(following.state, FediFollowing.ACCEPTED)

    def _follow_of_bob(self, state, follow_ap_id="https://example.com/users/alice/follows/1"):
        return FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=self.remote_actor,
            state=state,
            follow_ap_id=follow_ap_id,
        )

    def _answer(self, kind, answered):
        self._deliver(
            {
                "type": kind,
                "id": f"https://remote.example/{kind.lower()}s/9",
                "actor": self.remote_actor,
                "object": answered,
            }
        )

    def test_an_answer_naming_something_else_than_our_follow_leaves_it_alone(self):
        # GoToSocial answers a reply or a Like the same way, under its interaction policies.
        others = {
            "a Like": {"type": "Like", "id": "https://example.com/users/alice/likes/3"},
            "a note's id": "https://example.com/notes/3",
            "someone else's Follow": {
                "type": "Follow",
                "id": "https://example.com/users/carol/follows/2",
                "actor": "https://example.com/users/carol",
                "object": self.remote_actor,
            },
        }
        for name, answered in others.items():
            for kind, state in (
                ("Reject", FediFollowing.ACCEPTED),
                ("Accept", FediFollowing.PENDING),
            ):
                with self.subTest(kind=kind, answered=name):
                    FediFollowing.objects.all().delete()
                    self._follow_of_bob(state)

                    self._answer(kind, answered)

                    self.assertEqual(FediFollowing.objects.get().state, state)

    def test_an_answer_naming_our_follow_by_its_id_settles_it(self):
        for answered in (
            "https://example.com/users/alice/follows/1",
            {"id": "https://example.com/users/alice/follows/1"},
        ):
            with self.subTest(answered=answered):
                FediFollowing.objects.all().delete()
                self._follow_of_bob(FediFollowing.PENDING)

                self._answer("Accept", answered)

                self.assertEqual(FediFollowing.objects.get().state, FediFollowing.ACCEPTED)

                self._answer("Reject", answered)

                self.assertFalse(FediFollowing.objects.exists())

    def test_an_embedded_follow_of_ours_settles_the_follow_under_any_id(self):
        # NeoDB answers a follow made again with the id of the first one it accepted.
        for kept in ("", "https://example.com/users/alice/follows/2"):
            with self.subTest(kept=kept):
                FediFollowing.objects.all().delete()
                self._follow_of_bob(FediFollowing.PENDING, follow_ap_id=kept)

                self._answer(
                    "Accept",
                    {
                        "type": "Follow",
                        "id": "https://example.com/users/alice/follows/1",
                        "actor": self.actor.actor_id,
                        "object": self.remote_actor,
                    },
                )

                self.assertEqual(FediFollowing.objects.get().state, FediFollowing.ACCEPTED)

    def test_an_undo_naming_the_follow_by_its_id_removes_the_follower(self):
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=self.remote_actor,
            follow_ap_id="https://remote.example/follows/1",
            inbox="https://remote.example/inbox",
            state=FediFollower.ACCEPTED,
        )

        self._deliver(
            {
                "type": "Undo",
                "id": "https://remote.example/undo/3",
                "actor": self.remote_actor,
                "object": "https://remote.example/follows/1",
            }
        )

        self.assertFalse(FediFollower.objects.exists())

    def test_an_undo_naming_another_id_leaves_the_follower_alone(self):
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=self.remote_actor,
            follow_ap_id="https://remote.example/follows/1",
            inbox="https://remote.example/inbox",
            state=FediFollower.ACCEPTED,
        )

        self._deliver(
            {
                "type": "Undo",
                "id": "https://remote.example/undo/4",
                "actor": self.remote_actor,
                "object": "https://remote.example/likes/1",
            }
        )

        self.assertTrue(FediFollower.objects.exists())
