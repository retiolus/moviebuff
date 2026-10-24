"""What a server says when a member is erased, and why it has to say it early.

The whole of this feature rests on one thing being true: a request signed before
the account went is still a request a peer will accept afterwards. So that is
checked against the key itself here, not assumed.
"""

import base64
import json
from datetime import timedelta
from unittest.mock import Mock, patch

from celery.exceptions import Retry
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActor, FediFarewell, FediFollower
from fedi.services.farewell import say_goodbye
from fedi.tasks import FAREWELL_WINDOW, deliver_farewell
from notifications.models import Notification

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SayingGoodbyeTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        self.actor = self.user.fediactor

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
        """Otherwise their server shows the request as waiting for good."""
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

    def test_the_farewell_names_the_actor_as_what_is_deleted(self):
        self.follower("bob")
        say_goodbye(self.user)

        payload = json.loads(FediFarewell.objects.get().body)
        self.assertEqual(payload["type"], "Delete")
        self.assertEqual(payload["actor"], self.actor.actor_id)
        self.assertEqual(payload["object"], self.actor.actor_id)
        self.assertEqual(payload["to"], [PUBLIC])
        self.assertTrue(payload["id"].startswith("https://example.com/"))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AFarewellOutlivesTheAccountTests(TestCase):
    """The point of the whole arrangement, checked against the key it turns on."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        self.actor = self.user.fediactor
        self.public_key_pem = self.actor.public_key_pem
        FediFollower.objects.create(
            actor=self.actor,
            remote_actor_id="https://remote.example/users/bob",
            inbox="https://remote.example/users/bob/inbox",
            state=FediFollower.ACCEPTED,
        )

    def erase(self):
        # The patch is the outer one on purpose: a context manager exits before
        # the ones around it, so the capture has to run its callbacks while the
        # task is still stubbed. The other way round they run unstubbed, and the
        # suite quietly posts to the network.
        with patch("fedi.tasks.deliver_farewell.delay") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self.user.delete()
        return queued

    def test_the_row_survives_the_cascade_that_makes_it_necessary(self):
        self.erase()

        self.assertFalse(FediActor.objects.exists())
        self.assertEqual(FediFarewell.objects.count(), 1)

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
        # Raises if the bytes were not signed by this key; returns None if they were.
        load_pem_public_key(self.public_key_pem.encode()).verify(
            base64.b64decode(signature),
            signed.encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )

    def test_a_line_somebody_else_holds_about_them_goes_too(self):
        """No cascade reaches it: the column naming them is an address, not a relation."""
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
    def setUp(self):
        self.farewell = FediFarewell.objects.create(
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
        """The row is the last thing here holding the address of somebody erased."""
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

    def test_past_the_window_it_is_given_up_on_rather_than_retried(self):
        """Nothing here can re-sign, so a stale signature is not worth another POST."""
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
