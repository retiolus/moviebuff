"""Who a delivery to the shared inbox reaches."""

import json
from unittest.mock import patch

from django.test import RequestFactory, TestCase, override_settings

from fedi.models import (
    FediActivity,
    FediFollowing,
    FediInboxActivity,
)
from fedi.views import shared_inbox

AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
AS_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SharedInboxRoutingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor_id = cls.user.fediactor.actor_id
        cls.remote_actor = "https://remote.example/users/bob"

    def setUp(self):
        self.factory = RequestFactory()

    def post(self, activity, **meta):
        return self.factory.post(
            "/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=f'keyId="{self.remote_actor}#main-key",signature="c2ln"',
            **meta,
        )

    def test_follow_without_addressing_reaches_its_target(self):
        # Bookwyrm sends a Follow to the shared inbox with no `to` at all.
        follow = {
            "type": "Follow",
            "id": "https://remote.example/user/bob#follows/1",
            "actor": self.remote_actor,
            "object": self.actor_id,
        }
        with patch("fedi.views.process_inbox_activity.delay"):
            response = shared_inbox(self.post(follow))
        self.assertEqual(response.status_code, 202)
        record = FediInboxActivity.objects.get()
        self.assertEqual(record.actor, self.user.fediactor)

    def test_undo_of_a_follow_reaches_its_target(self):
        undo = {
            "type": "Undo",
            "id": "https://remote.example/user/bob#unfollows/1",
            "actor": self.remote_actor,
            "object": {
                "type": "Follow",
                "id": "https://remote.example/user/bob#follows/1",
                "actor": self.remote_actor,
                "object": self.actor_id,
            },
        }
        with patch("fedi.views.process_inbox_activity.delay"):
            response = shared_inbox(self.post(undo))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediInboxActivity.objects.count(), 1)

    def test_accept_of_our_follow_reaches_its_target(self):
        # We are the actor of the quoted Follow, never its object.
        accept = {
            "type": "Accept",
            "id": "https://remote.example/user/bob#accepts/1",
            "actor": self.remote_actor,
            "object": {
                "type": "Follow",
                "id": f"{self.actor_id}/follows/1",
                "actor": self.actor_id,
                "object": self.remote_actor,
            },
        }
        with patch("fedi.views.process_inbox_activity.delay"):
            response = shared_inbox(self.post(accept))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediInboxActivity.objects.count(), 1)

    def test_addressing_still_decides_when_there_is_some(self):
        create = {
            "type": "Create",
            "id": "https://remote.example/notes/1",
            "actor": self.remote_actor,
            "to": [self.actor_id],
            "object": {"type": "Note", "id": "https://remote.example/notes/1"},
        }
        with patch("fedi.views.process_inbox_activity.delay"):
            response = shared_inbox(self.post(create))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediInboxActivity.objects.get().actor, self.user.fediactor)

    def test_activity_about_nobody_here_is_not_queued(self):
        follow = {
            "type": "Follow",
            "id": "https://remote.example/user/bob#follows/2",
            "actor": self.remote_actor,
            "object": "https://elsewhere.example/users/carol",
        }
        with patch("fedi.views.process_inbox_activity.delay"):
            response = shared_inbox(self.post(follow))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediInboxActivity.objects.count(), 0)

    def test_a_public_post_reaches_the_accounts_that_follow_its_author(self):
        # Nothing in a public Create names us: it is addressed to the public collection and the
        # sender's followers, and we are one of them.
        FediFollowing.objects.create(
            actor=self.user.fediactor,
            remote_actor_id=self.remote_actor,
            state=FediFollowing.ACCEPTED,
        )
        create = {
            "type": "Create",
            "id": "https://remote.example/notes/9/activity",
            "actor": self.remote_actor,
            "to": [AS_PUBLIC],
            "cc": [f"{self.remote_actor}/followers"],
            "object": {"type": "Note", "id": "https://remote.example/notes/9"},
        }
        with patch("fedi.views.process_inbox_activity.delay"):
            response = shared_inbox(self.post(create))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediInboxActivity.objects.get().actor, self.user.fediactor)

    def test_a_public_post_from_a_stranger_is_not_queued(self):
        create = {
            "type": "Create",
            "id": "https://remote.example/notes/9/activity",
            "actor": self.remote_actor,
            "to": [AS_PUBLIC],
            "object": {"type": "Note", "id": "https://remote.example/notes/9"},
        }
        with patch("fedi.views.process_inbox_activity.delay"):
            response = shared_inbox(self.post(create))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediInboxActivity.objects.count(), 0)

    def test_a_pending_follow_does_not_make_us_a_recipient(self):
        FediFollowing.objects.create(
            actor=self.user.fediactor,
            remote_actor_id=self.remote_actor,
            state=FediFollowing.PENDING,
        )
        create = {
            "type": "Create",
            "id": "https://remote.example/notes/9/activity",
            "actor": self.remote_actor,
            "to": [AS_PUBLIC],
            "object": {"type": "Note", "id": "https://remote.example/notes/9"},
        }
        with patch("fedi.views.process_inbox_activity.delay"):
            shared_inbox(self.post(create))
        self.assertEqual(FediInboxActivity.objects.count(), 0)

    def test_a_reaction_to_our_note_reaches_the_account_that_wrote_it(self):
        # A Like names the note, never its author, and carries no addressing.
        note_id = "https://example.com/notes/2f1c8b1e-0a1e-4a0b-9d3a-3f2b1c4d5e6f"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/1b0a9c8d-7e6f-4a5b-8c9d-0e1f2a3b4c5d",
            type="Create",
            payload={"type": "Create", "object": {"id": note_id, "type": "Note"}},
        )
        like = {
            "type": "Like",
            "id": "https://remote.example/likes/1",
            "actor": self.remote_actor,
            "object": note_id,
        }
        with patch("fedi.views.process_inbox_activity.delay"):
            response = shared_inbox(self.post(like))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediInboxActivity.objects.get().actor, self.user.fediactor)

    def test_a_boost_reaches_the_author_as_well_as_the_followers(self):
        note_id = "https://example.com/notes/2f1c8b1e-0a1e-4a0b-9d3a-3f2b1c4d5e6f"
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activities/1b0a9c8d-7e6f-4a5b-8c9d-0e1f2a3b4c5d",
            type="Create",
            payload={"type": "Create", "object": {"id": note_id, "type": "Note"}},
        )
        announce = {
            "type": "Announce",
            "id": "https://remote.example/announces/1",
            "actor": self.remote_actor,
            "to": [AS_PUBLIC],
            "cc": [f"{self.remote_actor}/followers"],
            "object": note_id,
        }
        with patch("fedi.views.process_inbox_activity.delay"):
            response = shared_inbox(self.post(announce))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(FediInboxActivity.objects.get().actor, self.user.fediactor)

    def test_an_unsigned_delivery_is_refused(self):
        request = self.factory.post(
            "/inbox",
            json.dumps({"type": "Follow", "actor": self.remote_actor, "object": self.actor_id}),
            content_type=AP_CT,
        )
        response = shared_inbox(request)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(FediInboxActivity.objects.count(), 0)

    def test_a_post_is_read_up_to_a_megabyte_like_on_mastodon(self):
        FediFollowing.objects.create(
            actor=self.user.fediactor,
            remote_actor_id=self.remote_actor,
            state=FediFollowing.ACCEPTED,
        )
        for size, status in (
            (200 * 1024, 202),
            (1024 * 1024, 202),
            (1024 * 1024 + 1, 413),
            (3 * 1024 * 1024, 413),
        ):
            with self.subTest(size=size):
                create = {
                    "type": "Create",
                    "id": f"https://remote.example/notes/{size}/activity",
                    "actor": self.remote_actor,
                    "to": [AS_PUBLIC],
                    "object": {"type": "Note", "id": f"https://remote.example/notes/{size}"},
                }
                padding = size - len(json.dumps({**create, "content": ""}))
                create["content"] = "x" * padding
                with patch("fedi.views.process_inbox_activity.delay"):
                    response = shared_inbox(self.post(create))
                self.assertEqual(response.status_code, status)

    def test_a_length_that_is_no_number_is_refused(self):
        request = self.post({"type": "Follow", "actor": self.remote_actor}, CONTENT_LENGTH="abc")

        self.assertEqual(shared_inbox(request).status_code, 400)

    @override_settings(FEDI_INBOX_RATELIMIT=2)
    def test_one_delivery_costs_one_turn_of_the_rate_limit(self):
        # Two accounts follow the sender, so one post reaches two inboxes. It
        # must still count once, or a peer locks itself out on its own audience.
        from django.contrib.auth import get_user_model

        User = get_user_model()
        other = User.objects.create_user(username="bea", password="pwd")
        for actor in (self.user.fediactor, other.fediactor):
            FediFollowing.objects.create(
                actor=actor,
                remote_actor_id=self.remote_actor,
                state=FediFollowing.ACCEPTED,
            )
        create = {
            "type": "Create",
            "id": "https://remote.example/notes/9/activity",
            "actor": self.remote_actor,
            "to": [AS_PUBLIC],
            "object": {"type": "Note", "id": "https://remote.example/notes/9"},
        }
        with patch("fedi.views.process_inbox_activity.delay"):
            first = shared_inbox(self.post(create))
            second = shared_inbox(self.post(create))
            third = shared_inbox(self.post(create))
        self.assertEqual((first.status_code, second.status_code), (202, 202))
        self.assertEqual(third.status_code, 429)
        self.assertEqual(FediInboxActivity.objects.count(), 4)

    @override_settings(FEDI_INBOX_RATELIMIT=2, TRUSTED_PROXIES=["127.0.0.1"])
    def test_one_peer_spending_its_turn_does_not_cost_another(self):
        # Every delivery reaches gunicorn from nginx, so counted by the socket address the whole
        # Fediverse would share thirty deliveries a minute.
        def delivery(number):
            return {
                "type": "Create",
                "id": f"https://remote.example/notes/{number}/activity",
                "actor": self.remote_actor,
                "to": [AS_PUBLIC],
                "object": {"type": "Note", "id": f"https://remote.example/notes/{number}"},
            }

        with patch("fedi.views.process_inbox_activity.delay"):
            busy = [
                shared_inbox(self.post(delivery(number), HTTP_X_FORWARDED_FOR="203.0.113.7"))
                for number in range(3)
            ]
            other = shared_inbox(self.post(delivery(3), HTTP_X_FORWARDED_FOR="198.51.100.9"))

        self.assertEqual([answer.status_code for answer in busy], [202, 202, 429])
        self.assertEqual(other.status_code, 202)
