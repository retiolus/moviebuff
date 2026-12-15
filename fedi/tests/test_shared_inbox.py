"""Who a delivery to the shared inbox reaches."""

import json
from unittest.mock import patch

from django.db import transaction
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from fedi.keys import remember_key
from fedi.models import (
    FediActivity,
    FediFollower,
    FediFollowing,
    FediInboxActivity,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediRemoteReview,
    FediReply,
)
from fedi.views import inbox, shared_inbox
from movies.models import Movie
from notifications.models import Notification
from notifications.tests.harness import a_member, a_post
from tv.models import FediRemoteTvReview, TvShow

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

    def test_a_body_that_is_no_json_object_is_refused_before_it_is_kept(self):
        create = {
            "type": "Create",
            "id": "https://remote.example/notes/1/activity",
            "actor": self.remote_actor,
            "to": [self.actor_id],
            "object": {"type": "Note", "id": "https://remote.example/notes/1"},
        }
        bodies = {
            "a list": b"[]",
            "a number": b"1",
            "a string": b'"x"',
            "UTF-16": json.dumps(create).encode("utf-16"),
        }
        inboxes = {
            "shared": shared_inbox,
            "personal": lambda request: inbox(request, "alice"),
        }
        for body_name, body in bodies.items():
            for inbox_name, deliver in inboxes.items():
                with self.subTest(body=body_name, inbox=inbox_name):
                    request = self.factory.post(
                        "/inbox",
                        body,
                        content_type=AP_CT,
                        HTTP_SIGNATURE=f'keyId="{self.remote_actor}#main-key",signature="c2ln"',
                    )
                    with patch("fedi.views.process_inbox_activity.delay") as queued:
                        response = deliver(request)

                    self.assertEqual(response.status_code, 400)
                    queued.assert_not_called()
                    self.assertFalse(FediInboxActivity.objects.exists())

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
        # Fediverse would share one budget.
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

    @override_settings(
        FEDI_INBOX_RATELIMIT=3, FEDI_INBOX_NEW_KEY_RATELIMIT=1, TRUSTED_PROXIES=["127.0.0.1"]
    )
    def test_a_key_not_held_spends_the_smaller_budget(self):
        cases = ((None, "203.0.113.21", [202, 429, 429]), (True, "203.0.113.22", [202, 202, 202]))
        for held, address, expected in cases:
            with self.subTest(held=held):
                with (
                    patch("fedi.views.held_key_verdict", return_value=held),
                    patch("fedi.views.process_inbox_activity.delay"),
                ):
                    answers = [
                        shared_inbox(
                            self.post(
                                {
                                    "type": "Create",
                                    "id": f"https://remote.example/notes/{address}/{n}/activity",
                                    "actor": self.remote_actor,
                                    "to": [AS_PUBLIC],
                                    "object": {"type": "Note"},
                                },
                                HTTP_X_FORWARDED_FOR=address,
                            )
                        ).status_code
                        for n in range(3)
                    ]
                self.assertEqual(answers, expected)


NOTE = "https://remote.example/notes/7"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class APublicDeleteReachesWhoHoldsACopyTests(TestCase):
    """Mastodon addresses a Delete to the public alone, whoever holds the post."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.bea = a_member("bea")
        cls.bob = "https://remote.example/users/bob"
        cls.remote = FediRemoteActor.objects.create(
            id=cls.bob, username="bob", host="remote.example"
        )

    def deleted(self, deleted=NOTE, *, actor=None):
        """Deliver a public ``Delete`` of ``deleted`` and return the accounts it was queued for."""
        actor = actor or self.bob
        delete = {
            "id": f"{actor}#delete",
            "type": "Delete",
            "actor": actor,
            "to": [AS_PUBLIC],
            "object": deleted,
        }
        request = RequestFactory().post(
            "/inbox",
            json.dumps(delete),
            content_type=AP_CT,
            HTTP_SIGNATURE=f'keyId="{actor}#main-key",signature="c2ln"',
        )
        with (
            patch("fedi.views.process_inbox_activity.delay"),
            patch("fedi.views.held_key_verdict", return_value=True),
        ):
            self.assertEqual(shared_inbox(request).status_code, 202)
        return sorted(FediInboxActivity.objects.values_list("actor__user__username", flat=True))

    def answer(self, ap_id=NOTE):
        note = a_post(self.bea)
        return FediReply.objects.create(
            parent=FediActivity.objects.get(payload__object__id=note),
            parent_note_id=note,
            ap_id=ap_id,
            author_actor_id=self.bob,
            published=timezone.now(),
            raw={},
        )

    def test_an_answer_held_here_is_deleted_for_the_owner_of_its_thread(self):
        self.answer()

        for shape in ({"id": NOTE, "type": "Tombstone"}, NOTE, f"{NOTE}/"):
            with self.subTest(shape=shape):
                FediInboxActivity.objects.all().delete()
                self.assertEqual(self.deleted(shape), ["bea"])

    def test_a_held_mention_is_deleted_for_the_member_it_was_for(self):
        FediInboxActivity.objects.create(
            actor=self.bea.fediactor,
            body="{}",
            status=FediInboxActivity.HELD,
            held_reasons=["links"],
            held_sender=self.bob,
            held_note_id=NOTE,
        )

        self.deleted()

        self.assertEqual(
            FediInboxActivity.objects.exclude(status="held").get().actor.user, self.bea
        )

    def test_a_line_about_it_is_deleted_for_the_member_it_was_for(self):
        Notification.objects.create(
            recipient=self.bea,
            kind=Notification.MENTION,
            object_id=NOTE,
            group_key="mention",
            group_opened_at=timezone.now(),
        )

        self.assertEqual(self.deleted(), ["bea"])

    def test_a_copy_kept_for_nobody_in_particular_reaches_one_account(self):
        stores = (
            (
                "activity",
                lambda: FediRemoteActivity.objects.create(
                    remote_actor=self.remote,
                    ap_id=f"{NOTE}/activity",
                    type="Create",
                    payload={"type": "Create", "object": {"id": f"{NOTE}/", "type": "Note"}},
                ),
            ),
            (
                "list",
                lambda: FediRemoteList.objects.create(
                    remote_actor=self.remote,
                    note_id=NOTE,
                    list_id=f"{NOTE}/list",
                    href=NOTE,
                    published=timezone.now(),
                    updated=timezone.now(),
                ),
            ),
            (
                "review",
                lambda: FediRemoteReview.objects.create(
                    ap_id=NOTE, remote_actor=self.remote, movie=Movie.objects.create(title="Heat")
                ),
            ),
            (
                "series review",
                lambda: FediRemoteTvReview.objects.create(
                    ap_id=f"{NOTE}/",
                    remote_actor=self.remote,
                    show=TvShow.objects.create(tmdb_id=1396, title="Breaking Bad"),
                ),
            ),
        )
        for kept, store in stores:
            with self.subTest(kept=kept), transaction.atomic():
                store()

                self.assertEqual(len(self.deleted()), 1)
                transaction.set_rollback(True)

    def test_what_is_held_nowhere_is_queued_for_nobody(self):
        self.assertEqual(self.deleted(), [])

    def test_addresses_naming_no_server_are_not_one_server(self):
        Notification.objects.create(
            recipient=self.bea,
            kind=Notification.ALERT_HEALTH,
            object_id="moviebuff:health",
            group_key="health",
            group_opened_at=timezone.now(),
        )

        self.assertEqual(self.deleted("moviebuff:health", actor="moviebuff:x"), [])

    def test_a_server_deletes_only_what_it_published(self):
        self.answer(ap_id="https://elsewhere.example/notes/7")

        self.assertEqual(self.deleted("https://elsewhere.example/notes/7"), [])

    def test_an_account_whose_key_is_held_is_forgotten_once(self):
        FediFollower.objects.create(
            actor=self.bea.fediactor, remote_actor_id=self.bob, state=FediFollower.ACCEPTED
        )
        remember_key(f"{self.bob}#main-key", self.bob, "-----BEGIN PUBLIC KEY-----")

        self.assertEqual(self.deleted(self.bob), ["bea"])

    def test_an_account_whose_key_is_not_held_cannot_be_checked_and_is_not_queued(self):
        FediFollower.objects.create(
            actor=self.bea.fediactor, remote_actor_id=self.bob, state=FediFollower.ACCEPTED
        )

        self.assertEqual(self.deleted(self.bob), [])
