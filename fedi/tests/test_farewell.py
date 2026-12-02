"""What a server says when a member is erased, and why it has to say it early."""

import base64
import json
from datetime import timedelta
from unittest.mock import Mock, patch

from celery.exceptions import Retry
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediActor,
    FediAddressedInbox,
    FediFarewell,
    FediFollower,
    FediFollowing,
)
from fedi.services.domains import SUSPEND, block_domain
from fedi.services.farewell import say_goodbye
from fedi.services.peer_reactions import record_reaction
from fedi.services.replies import ingest_reply
from fedi.tasks import FAREWELL_WINDOW, deliver_farewell, send_follow, send_to_actor
from notifications.models import Notification

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SayingGoodbyeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor

    def follower(self, name, *, host="remote.example", shared=""):
        return FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id=f"https://{host}/users/{name}",
            inbox=f"https://{host}/users/{name}/inbox",
            shared_inbox=shared,
            state=FediFollower.ACCEPTED,
        )

    def test_one_farewell_per_inbox_that_holds_the_member(self):
        self.follower("bob")
        self.follower("carol", host="other.example")

        self.assertEqual(say_goodbye(self.user), 2)
        self.assertCountEqual(
            FediFarewell.objects.values_list("inbox", flat=True),
            [
                "https://remote.example/users/bob/inbox",
                "https://other.example/users/carol/inbox",
            ],
        )

    def test_a_server_behind_one_shared_inbox_is_told_once(self):
        shared = "https://remote.example/inbox"
        self.follower("bob", shared=shared)
        self.follower("dave", shared=shared)

        self.assertEqual(say_goodbye(self.user), 1)
        self.assertEqual(FediFarewell.objects.get().inbox, shared)

    def test_a_request_that_never_left_is_not_repeated(self):
        self.follower("bob")
        say_goodbye(self.user)

        self.assertEqual(say_goodbye(self.user), 0)
        self.assertEqual(FediFarewell.objects.count(), 1)

    def test_nobody_follows_them_so_there_is_nobody_to_tell(self):
        self.assertEqual(say_goodbye(self.user), 0)
        self.assertFalse(FediFarewell.objects.exists())

    def test_a_request_still_waiting_is_told_the_account_is_gone(self):
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://remote.example/users/eve",
            inbox="https://remote.example/users/eve/inbox",
            state=FediFollower.PENDING,
        )

        self.assertEqual(say_goodbye(self.user), 1)

    def test_a_follower_turned_away_is_not(self):
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://remote.example/users/eve",
            inbox="https://remote.example/users/eve/inbox",
            state=FediFollower.BLOCKED,
        )

        self.assertEqual(say_goodbye(self.user), 0)

    def answer_directly(self, actor_id, target, *, shared="", status=202):
        """Post to ``target`` the way an answer to a named account goes out."""
        document = {"id": target, "inbox": f"{target}/inbox"}
        if shared:
            document["endpoints"] = {"sharedInbox": shared}
        with (
            patch("fedi.tasks.fetch_actor", return_value=document),
            patch("fedi.tasks.post_activity") as posted,
        ):
            posted.return_value.status_code = status
            send_to_actor.run(actor_id, target, {"type": "Create"})

    def test_an_account_answered_directly_that_does_not_follow_is_told_too(self):
        self.answer_directly(self.actor.id, "https://elsewhere.example/users/zoe")

        self.assertEqual(say_goodbye(self.user), 1)
        self.assertEqual(
            FediFarewell.objects.get().inbox, "https://elsewhere.example/users/zoe/inbox"
        )

    def a_note(self):
        note_id = "https://example.com/notes/1"
        FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/activities/1",
            type="Create",
            payload={"type": "Create", "object": {"id": note_id, "type": "Note"}},
        )
        return note_id

    def stranger(self, name="zoe", *, inbox=""):
        actor_id = f"https://elsewhere.example/users/{name}"
        return {
            "id": actor_id,
            "type": "Person",
            "inbox": inbox or f"{actor_id}/inbox",
            "endpoints": {"sharedInbox": "https://elsewhere.example/inbox"},
        }

    def test_a_server_whose_account_liked_a_post_is_told_too(self):
        note_id = self.a_note()
        zoe = self.stranger()
        like = {"id": f"{zoe['id']}#likes/1", "type": "Like", "object": note_id}

        self.assertTrue(record_reaction(like, zoe["id"], reactor=zoe))

        self.assertEqual(say_goodbye(self.user), 1)
        self.assertEqual(FediFarewell.objects.get().inbox, "https://elsewhere.example/inbox")

    def test_a_server_whose_account_answered_a_post_is_told_too(self):
        note_id = self.a_note()
        zoe = self.stranger()
        answer = {
            "id": f"{zoe['id']}/statuses/1",
            "type": "Note",
            "attributedTo": zoe["id"],
            "inReplyTo": note_id,
            "content": "<p>Seen it too.</p>",
            "to": [PUBLIC],
        }

        self.assertIsNotNone(ingest_reply(answer, author=zoe))

        self.assertEqual(say_goodbye(self.user), 1)
        self.assertEqual(FediFarewell.objects.get().inbox, "https://elsewhere.example/inbox")

    def test_an_inbox_a_reacting_account_names_on_another_server_is_not_taken(self):
        note_id = self.a_note()
        zoe = self.stranger(inbox="https://victim.example/inbox")
        like = {"id": f"{zoe['id']}#likes/1", "type": "Like", "object": note_id}

        record_reaction(like, zoe["id"], reactor=zoe)

        self.assertEqual(say_goodbye(self.user), 0)

    def test_a_server_reached_both_ways_is_told_once_at_its_shared_inbox(self):
        shared = "https://remote.example/inbox"
        self.follower("bob", shared=shared)
        self.answer_directly(self.actor.id, "https://remote.example/users/bob", shared=shared)

        self.assertEqual(say_goodbye(self.user), 1)
        self.assertEqual(FediFarewell.objects.get().inbox, shared)

    def test_an_inbox_is_kept_even_when_the_send_to_it_was_refused(self):
        # Told about an account it may never have heard of costs that server
        # nothing; left holding an answer it did take, and never told, does.
        with self.assertRaises(Retry):
            self.answer_directly(self.actor.id, "https://elsewhere.example/users/zoe", status=500)

        self.assertEqual(say_goodbye(self.user), 1)

    def test_an_account_followed_is_told_too(self):
        target = "https://elsewhere.example/users/zoe"
        following = FediFollowing.objects.create(actor=self.actor, remote_actor_id=target)
        with (
            patch(
                "fedi.tasks.fetch_actor", return_value={"id": target, "inbox": f"{target}/inbox"}
            ),
            patch("fedi.tasks.post_activity") as posted,
        ):
            posted.return_value.status_code = 202
            send_follow.run(following.id)

        self.assertEqual(say_goodbye(self.user), 1)

    def test_a_server_the_moderators_suspended_is_told_nothing(self):
        self.answer_directly(self.actor.id, "https://elsewhere.example/users/zoe")
        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="elsewhere.example", severity=SUSPEND)

        self.assertEqual(say_goodbye(self.user), 0)

    def test_an_inbox_too_long_to_keep_is_not_kept(self):
        target = "https://elsewhere.example/users/" + "z" * 500

        self.answer_directly(self.actor.id, target)

        self.assertFalse(FediAddressedInbox.objects.exists())

    def test_nothing_goes_out_for_an_account_erased_while_the_send_waited(self):
        target = "https://elsewhere.example/users/zoe"
        with (
            patch(
                "fedi.tasks.fetch_actor", return_value={"id": target, "inbox": f"{target}/inbox"}
            ),
            patch("fedi.tasks.post_activity") as posted,
            patch.object(FediAddressedInbox.objects, "get_or_create", side_effect=IntegrityError),
        ):
            self.assertFalse(send_to_actor.run(self.actor.id, target, {"type": "Like"}))

        posted.assert_not_called()

    def test_a_shared_inbox_on_another_server_is_not_where_the_farewell_goes(self):
        self.answer_directly(
            self.actor.id,
            "https://elsewhere.example/users/zoe",
            shared="https://third.example/collect",
        )

        self.assertEqual(
            list(FediAddressedInbox.objects.values_list("inbox", flat=True)),
            ["https://elsewhere.example/users/zoe/inbox"],
        )

    def test_a_shared_inbox_that_is_not_an_address_leaves_the_account_s_own(self):
        target = "https://elsewhere.example/users/zoe"
        document = {"id": target, "inbox": f"{target}/inbox", "endpoints": {"sharedInbox": [1]}}
        with (
            patch("fedi.tasks.fetch_actor", return_value=document),
            patch("fedi.tasks.post_activity") as posted,
        ):
            posted.return_value.status_code = 202
            send_to_actor.run(self.actor.id, target, {"type": "Like"})

        self.assertEqual(say_goodbye(self.user), 1)

    def test_what_the_server_sent_in_its_own_name_is_not_the_members(self):
        self.answer_directly(None, "https://elsewhere.example/users/zoe")

        self.assertEqual(say_goodbye(self.user), 0)

    def test_the_farewell_names_the_actor_as_what_is_deleted(self):
        self.follower("bob")
        say_goodbye(self.user)

        payload = json.loads(FediFarewell.objects.get().body)
        self.assertEqual(payload["type"], "Delete")
        self.assertEqual(payload["actor"], self.actor.actor_id)
        self.assertEqual(payload["object"], self.actor.actor_id)
        self.assertEqual(payload["to"], [PUBLIC])
        # A fragment of the actor, as Mastodon spells it, with a uuid: a name erased can come back.
        self.assertTrue(payload["id"].startswith(f"{self.actor.actor_id}#delete/"))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AFarewellOutlivesTheAccountTests(TestCase):
    """The point of the whole arrangement, checked against the key it turns on."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor
        cls.public_key_pem = cls.actor.public_key_pem
        FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://remote.example/users/bob",
            inbox="https://remote.example/users/bob/inbox",
            state=FediFollower.ACCEPTED,
        )

    def erase(self):
        # The patch is the outer one: a context manager exits before the ones around it, so the
        # capture must run its callbacks while the task is still stubbed.
        with patch("fedi.tasks.deliver_farewell.delay") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self.user.delete()
        return queued

    def test_the_row_survives_the_cascade_that_makes_it_necessary(self):
        self.erase()

        self.assertFalse(FediActor.objects.exists())
        self.assertEqual(FediFarewell.objects.count(), 1)

    def test_its_address_says_it_is_gone_until_somebody_takes_the_name(self):
        self.erase()

        as2 = {"HTTP_ACCEPT": "application/activity+json"}
        for path in (
            "/users/alice",
            "/users/ALICE",
            "/users/alice/outbox",
            "/users/alice/followers",
        ):
            self.assertEqual(self.client.get(path, **as2).status_code, 410, path)
        for resource in ("acct:Alice@example.com", "https://example.com/users/alice"):
            finger = self.client.get("/.well-known/webfinger", {"resource": resource})
            self.assertEqual(finger.status_code, 410, resource)
        self.assertEqual(self.client.get("/users/alice").status_code, 404)
        self.assertEqual(self.client.get("/users/zoe", **as2).status_code, 404)

        get_user_model().objects.create_user(username="Alice", password="pwd")
        self.assertEqual(self.client.get("/users/Alice", **as2).status_code, 200)
        self.assertEqual(self.client.get("/users/alice", **as2).status_code, 301)

    def test_a_member_who_never_federated_leaves_no_name_behind(self):
        quiet = get_user_model().objects.create_user(username="dora", password="pwd")
        quiet.userprofile.fedi_enabled = False
        quiet.userprofile.save()
        quiet.delete()

        self.assertEqual(
            self.client.get("/users/dora", HTTP_ACCEPT="application/activity+json").status_code,
            404,
        )
        finger = self.client.get("/.well-known/webfinger", {"resource": "acct:dora@example.com"})
        self.assertEqual(finger.status_code, 404)

    def test_it_is_queued_once_the_deletion_has_committed(self):
        queued = self.erase()

        farewell = FediFarewell.objects.get()
        queued.assert_called_once_with(farewell.id)

    def test_what_was_signed_still_verifies_once_the_key_is_gone(self):
        self.erase()
        farewell = FediFarewell.objects.get()

        signed = (
            "(request-target): post /users/bob/inbox\n"
            f"host: {farewell.headers['Host']}\n"
            f"date: {farewell.headers['Date']}\n"
            f"digest: {farewell.headers['Digest']}\n"
            f"content-type: {farewell.headers['Content-Type']}"
        )
        signature = farewell.headers["Signature"].split('signature="')[1].rstrip('"')
        load_pem_public_key(self.public_key_pem.encode()).verify(
            base64.b64decode(signature),
            signed.encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )

    def test_a_line_somebody_else_holds_about_them_goes_too(self):
        reader = get_user_model().objects.create_user(username="bob", password="pwd")
        kept = Notification.objects.create(
            recipient=reader,
            kind=Notification.LIKE,
            ap_id="https://example.com/activities/1",
            actor_id="https://remote.example/users/stranger",
            group_key="stranger",
            group_opened_at=timezone.now(),
        )
        Notification.objects.create(
            recipient=reader,
            kind=Notification.LIKE,
            ap_id="https://example.com/activities/2",
            actor_id=self.actor.actor_id,
            group_key="alice",
            group_opened_at=timezone.now(),
        )

        self.erase()

        self.assertCountEqual(Notification.objects.values_list("pk", flat=True), [kept.pk])

    def test_a_member_erased_without_federation_on_says_nothing(self):
        with (
            override_settings(ACTIVITYPUB_ENABLED=False),
            patch("fedi.tasks.deliver_farewell.delay") as queued,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.user.delete()

        self.assertFalse(FediFarewell.objects.exists())
        queued.assert_not_called()


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class DeliveringAFarewellTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.farewell = FediFarewell.objects.create(
            actor_id="https://example.com/users/alice",
            inbox="https://remote.example/inbox",
            body=json.dumps({"type": "Delete"}),
            headers={"Date": "Mon, 15 Sep 2026 06:00:00 GMT"},
        )

    def sending(self, status):
        response = Mock(status_code=status, text="no") if status else None
        return patch("fedi.tasks.post_as_it_was_signed", return_value=response)

    def test_an_inbox_that_took_it_is_not_asked_twice(self):
        with self.sending(202):
            self.assertIs(deliver_farewell(self.farewell.id), True)

        with self.sending(202) as sent:
            deliver_farewell(self.farewell.id)
        sent.assert_not_called()

    def test_nothing_naming_the_member_is_left_once_it_has_been_said(self):
        with self.sending(202):
            deliver_farewell(self.farewell.id)

        self.assertFalse(FediFarewell.objects.exists())

    def test_the_bytes_go_out_exactly_as_they_were_signed(self):
        with self.sending(202) as sent:
            deliver_farewell(self.farewell.id)

        sent.assert_called_once_with(
            self.farewell.inbox, self.farewell.body.encode(), self.farewell.headers
        )

    def test_a_refusal_inside_the_window_is_tried_again(self):
        with (
            self.sending(502),
            patch.object(deliver_farewell, "retry", side_effect=Retry()) as retry,
            self.assertRaises(Retry),
        ):
            deliver_farewell(self.farewell.id)

        retry.assert_called_once()
        self.farewell.refresh_from_db()
        self.assertEqual(self.farewell.attempts, 1)
        self.assertEqual(self.farewell.last_error, "no")

    def test_an_inbox_that_refused_it_for_good_is_not_asked_again(self):
        for status in (403, 404, 410):
            with (
                self.subTest(status=status),
                self.sending(status),
                patch.object(deliver_farewell, "retry", side_effect=Retry()) as retry,
            ):
                farewell = FediFarewell.objects.create(
                    actor_id=self.farewell.actor_id, inbox=f"https://gone{status}.example/inbox"
                )
                self.assertIs(deliver_farewell(farewell.id), False)

                retry.assert_not_called()
                self.assertFalse(FediFarewell.objects.filter(pk=farewell.pk).exists())

    def test_past_the_window_it_is_given_up_on_rather_than_retried(self):
        FediFarewell.objects.filter(pk=self.farewell.pk).update(
            created_at=timezone.now() - FAREWELL_WINDOW - timedelta(minutes=1)
        )

        with (
            self.sending(502),
            patch.object(deliver_farewell, "retry", side_effect=Retry()) as retry,
        ):
            self.assertIs(deliver_farewell(self.farewell.id), False)

        retry.assert_not_called()
        self.assertFalse(FediFarewell.objects.exists())
