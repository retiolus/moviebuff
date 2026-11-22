"""The hook: no session, no CSRF; the URL secret picks the account, never the payload."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from connections import ingest, tasks, views
from connections.ingest import MAX_BODY_BYTES
from connections.models import InboxEvent, MediaServerConnection

THEIR_ACCOUNT = "b3e1f0a24c5d4e6f8091a2b3c4d5e6f7"
SOMEBODY_ELSE = "0f9e8d7c6b5a4938271605f4e3d2c1b0"


def an_event(account=THEIR_ACCOUNT, name="Reader"):
    return json.dumps(
        {
            "version": 1,
            "event": "watched",
            "user_id": account,
            "user_name": name,
            "item": {
                "type": "Movie",
                "name": "The Matrix",
                "year": 1999,
                "provider_ids": {"Tmdb": "603"},
            },
            "state": {"played": True, "played_at": "2026-08-20T20:30:00.0000000Z"},
        }
    )


class HookTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Counted in the cache, which no test rolls back: a spent burst leaks into the next test.
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.user)

    def address(self, secret=None):
        return reverse("connection_hook", args=[secret or self.connection.secret])

    def send(self, body=None, *, secret=None, client=None):
        client = client or self.client
        # Nothing is read here: the answer must go back before any internet call.
        with patch.object(tasks.process_event, "apply_async") as handed_over:
            response = client.post(
                self.address(secret),
                data=an_event() if body is None else body,
                content_type="application/json",
            )
        return response, handed_over

    def test_an_event_from_a_connected_server_is_filed_and_answered_at_once(self):
        response, handed_over = self.send()

        self.assertEqual(response.status_code, 202)
        event = InboxEvent.objects.get()
        self.assertEqual(event.connection, self.connection)
        self.assertEqual(event.status, InboxEvent.RECEIVED)
        self.assertIn("The Matrix", event.body)
        # Handed to a worker, not read: the sender holds a socket open. Late enough for a whole
        # season marked at once to be in.
        handed_over.assert_called_once_with((event.pk,), countdown=tasks.BURST_WAIT)

    def test_an_address_nobody_holds_files_nothing_and_says_nothing(self):
        response, handed_over = self.send(secret="not-a-secret-anybody-was-given")

        # The same 404 as a deleted connection: nothing says whether a secret exists.
        self.assertEqual(response.status_code, 404)
        self.assertFalse(InboxEvent.objects.exists())
        handed_over.assert_not_called()

    def test_the_hook_is_not_a_page_anybody_can_open(self):
        response = self.client.get(self.address())

        self.assertEqual(response.status_code, 405)
        self.assertFalse(InboxEvent.objects.exists())

    def test_a_body_past_the_cap_is_refused_before_anything_is_written(self):
        response, handed_over = self.send(b"x" * (MAX_BODY_BYTES + 1))

        self.assertEqual(response.status_code, 413)
        self.assertFalse(InboxEvent.objects.exists())
        handed_over.assert_not_called()

    def test_the_member_written_to_is_the_one_holding_the_secret(self):
        # An event posted to one address naming another member's account: the secret picks the
        # account.
        stranger = get_user_model().objects.create_user("stranger", password="pass-for-tests")
        theirs = MediaServerConnection.objects.create(
            user=stranger, remote_user_id=SOMEBODY_ELSE, remote_user_name="Stranger"
        )

        response, _handed_over = self.send(an_event(account=SOMEBODY_ELSE, name="Stranger"))

        self.assertEqual(response.status_code, 202)
        event = InboxEvent.objects.get()
        self.assertEqual(event.connection, self.connection)
        self.assertEqual(event.connection.user, self.user)
        self.assertFalse(theirs.events.exists())

    def test_a_server_sending_more_than_its_minute_allows_is_held_off(self):
        # A burst must clear (a season played sends one event per episode in a second); the bound is
        # for a hook left on every tick. The clock is held still so the minute cannot be straddled.
        with patch("moviebuff.throttle.time.time", return_value=60.0):
            for _spent in range(views.HOOK_RATELIMIT):
                self.send()

            response, handed_over = self.send()

        self.assertEqual(response.status_code, 429)
        self.assertEqual(InboxEvent.objects.count(), views.HOOK_RATELIMIT)
        handed_over.assert_not_called()

    def test_a_connection_only_ever_keeps_its_recent_history(self):
        # Every row is a body somebody else's machine sized; the member's viewings are kept
        # elsewhere.
        for spent in range(ingest.KEPT_EVENTS + 3):
            InboxEvent.objects.create(connection=self.connection, body=f"{{}}{spent}")

        self.send()

        self.assertEqual(self.connection.events.count(), ingest.KEPT_EVENTS)
        self.assertIn("The Matrix", self.connection.events.first().body)

    def test_an_event_the_broker_refused_is_taken_along_by_the_next_one(self):
        # The first event that reaches the worker takes the stalled ones: otherwise the window drops
        # them unread.
        with patch.object(tasks.process_event, "apply_async", side_effect=OSError("no broker")):
            self.client.post(self.address(), data=an_event(), content_type="application/json")
        stalled = InboxEvent.objects.get()
        self.assertEqual(stalled.status, InboxEvent.RECEIVED)
        self.assertNotEqual(stalled.outcome, "")

        _response, handed_over = self.send()

        self.assertEqual(handed_over.call_count, 2)
        self.assertIn(
            (((stalled.pk,),), {"countdown": tasks.BURST_WAIT}), handed_over.call_args_list
        )
        stalled.refresh_from_db()
        # Cleared as it goes, so the next event does not hand it over again.
        self.assertEqual(stalled.outcome, "")

    def test_an_event_a_dying_worker_was_holding_is_handed_back_rather_than_lost(self):
        # A queued event wrote no reason, so nothing offers it again: the broker must wait for the
        # work, or a deploy loses a viewing.
        self.assertTrue(tasks.process_event.acks_late)
        self.assertTrue(tasks.process_event.reject_on_worker_lost)

    def test_an_event_still_waiting_its_turn_is_never_handed_over_twice(self):
        _first, _handed = self.send()

        _second, handed_over = self.send()

        self.assertEqual(handed_over.call_count, 1)

    def test_a_media_server_carries_no_csrf_token_and_needs_none(self):
        # A client enforcing the CSRF check would catch a decorator dropped from this view: no
        # browser calls it.
        response, _handed_over = self.send(client=Client(enforce_csrf_checks=True))

        self.assertEqual(response.status_code, 202)
        self.assertEqual(InboxEvent.objects.count(), 1)
